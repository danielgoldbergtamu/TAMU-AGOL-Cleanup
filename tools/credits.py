"""ArcGIS Online credits: the balance, each account's use per day and service, and the organization's credit reports
(kubernetes-config#312; Dan, 9 December 2026: "track the credit usage and remaining balance over time"; D-0186, D-0188).

Why: credits run out (299,612 left on 9 December 2026, about five weeks at November's rate), and 98% of them pay for
feature storage. What the cleanup removes shows up here as credits no longer spent.

What it reads, all with the read-only service account (agol_db.agol_gis, which refuses any account that can do more
than view), and changes nothing in ArcGIS Online:
  - the balance: portals/self, subscriptionInfo.availableCredits, once a run;
  - the use: portals/<org>/usage, credits per day (UTC), per account, per service (groupby username,stype) and per
    kind (groupby username,etype: "stg" storage, "svcusg" transactions). ArcGIS Online keeps a rolling two years and
    drops the oldest day every day, so a run first takes the newest days again (they settle late: REFRESH_DAYS), then
    fills any day not yet taken, oldest first, until --max-minutes. 7 days a request (30 timed out, 9 December 2026);
  - the credit reports (Administrative Report items with a "ReportKey ACCOUNT CREDITS ..." keyword, owned by
    AGOL_CREDIT_REPORT_OWNER): each one not yet taken in, or changed since, downloaded and parsed. A check on the use
    above, and the only record before the usage API's two years. Without the setting, reports are skipped.

Storage is charged to the organization, not to an account, in all of these (the row with no username, and the
report's row named after the organization); per-account storage comes from the item history (hist_organizationitems,
the site's Credits page).

Tables (the job database; copied to Postgres after the step):
  CREDITS_Balance       taken_at, available_credits, license_type, license_state, license_expires
  CREDITS_Usage         day, username, stype, credits      nonzero only; username "" is the organization
  CREDITS_UsageKind     day, username, etype, credits      nonzero only
  CREDITS_UsageDays     day, taken_at                      the days taken (zero-use days included)
  CREDITS_Report        item_id, title, kind, period_start, period_end, generated, modified, taken_at, rows
  CREDITS_ReportUsage   item_id, consumer, app, service, credits      nonzero only

Usage: python tools/credits.py [--max-minutes 20] [--no-reports]
"""
import argparse
import datetime
import io
import os
import re
import sys
import tempfile
import time

import pandas as pd

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from dotenv import load_dotenv  # noqa: E402
load_dotenv(os.path.join(REPO, ".env"), override=True)
import agol_db as db  # noqa: E402

UTC = datetime.timezone.utc
CHUNK_DAYS = 7          # days a usage request
REFRESH_DAYS = 4        # the newest days, taken again every run (the usage API fills them in late)
KEEP_DAYS = 729         # how far back the usage API answers (7 December 2024 worked on 9 December 2026; June 2024 did not)
REPORT_KEY = "ReportKey ACCOUNT CREDITS"
ORG = ""                # the username of the organization's own rows


def day_ms(d):
    return int(datetime.datetime(d.year, d.month, d.day, tzinfo=UTC).timestamp() * 1000)


def usage_rows(answer, by):
    """The nonzero (day, username, <by>, credits) of one usage answer."""
    out = []
    for d in (answer or {}).get("data") or []:
        for t, v in d.get("credits") or []:
            c = float(v or 0)
            if c:
                out.append((datetime.datetime.fromtimestamp(int(t) / 1000, UTC).date(), d.get("username") or ORG, d.get(by) or "", c))
    return out


def ensure(con):
    con.execute("CREATE TABLE IF NOT EXISTS CREDITS_Usage (day DATE, username VARCHAR, stype VARCHAR, credits DOUBLE)")
    con.execute("CREATE TABLE IF NOT EXISTS CREDITS_UsageKind (day DATE, username VARCHAR, etype VARCHAR, credits DOUBLE)")
    con.execute("CREATE TABLE IF NOT EXISTS CREDITS_UsageDays (day DATE, taken_at TIMESTAMP)")
    con.execute("CREATE TABLE IF NOT EXISTS CREDITS_Balance (taken_at TIMESTAMP, available_credits DOUBLE, license_type VARCHAR, "
                "license_state VARCHAR, license_expires TIMESTAMP)")
    con.execute("CREATE TABLE IF NOT EXISTS CREDITS_Report (item_id VARCHAR, title VARCHAR, kind VARCHAR, period_start TIMESTAMP, "
                "period_end TIMESTAMP, generated VARCHAR, modified BIGINT, taken_at TIMESTAMP, \"rows\" INTEGER)")
    con.execute("CREATE TABLE IF NOT EXISTS CREDITS_ReportUsage (item_id VARCHAR, consumer VARCHAR, app VARCHAR, service VARCHAR, credits DOUBLE)")


def store_usage(con, first, last, by_stype, by_etype, now=None):
    """Days first..last (inclusive) replaced by these rows, and recorded as taken."""
    now = now or datetime.datetime.now()
    con.execute("BEGIN")
    try:
        for t in ("CREDITS_Usage", "CREDITS_UsageKind", "CREDITS_UsageDays"):
            con.execute(f"DELETE FROM {t} WHERE day BETWEEN ? AND ?", [first, last])
        if by_stype:
            con.executemany("INSERT INTO CREDITS_Usage VALUES (?, ?, ?, ?)", by_stype)
        if by_etype:
            con.executemany("INSERT INTO CREDITS_UsageKind VALUES (?, ?, ?, ?)", by_etype)
        days = [first + datetime.timedelta(days=i) for i in range((last - first).days + 1)]
        con.executemany("INSERT INTO CREDITS_UsageDays VALUES (?, ?)", [(d, now) for d in days])
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise


def chunks_to_take(taken, today, max_back=KEEP_DAYS, refresh=REFRESH_DAYS, size=CHUNK_DAYS):
    """The (first, last) day ranges a run takes, in order: the newest refresh days again, then every day not yet taken
    from the oldest the API still answers, oldest first, in pieces of at most size days. Yesterday is the newest day
    (today is not over)."""
    newest = today - datetime.timedelta(days=1)
    oldest = today - datetime.timedelta(days=max_back)
    out = [(newest - datetime.timedelta(days=refresh - 1), newest)]
    again = {out[0][0] + datetime.timedelta(days=i) for i in range(refresh)}
    missing = [oldest + datetime.timedelta(days=i) for i in range((newest - oldest).days + 1)]
    missing = [d for d in missing if d not in taken and d not in again]
    run = []
    for d in missing:
        if run and ((d - run[-1]).days != 1 or len(run) == size):
            out.append((run[0], run[-1]))
            run = []
        run.append(d)
    if run:
        out.append((run[0], run[-1]))
    return out


def take_usage(con, get, today, max_minutes, log=print):
    """Every chunk chunks_to_take gives, until max_minutes (0: no cap). get(params) answers the usage API. A chunk the
    API refuses at the old end (out of its two years since this run's list) is recorded as taken, empty."""
    taken = {d for (d,) in con.execute("SELECT day FROM CREDITS_UsageDays").fetchall()}
    started, done, rows = time.time(), 0, 0
    todo = chunks_to_take(taken, today)
    for first, last in todo:
        if max_minutes and time.time() - started > max_minutes * 60:
            log(f"usage: stopped at the {max_minutes}-minute cap; {len(todo) - done} piece(s) left for the next run")
            break
        params = {"startTime": day_ms(first), "endTime": day_ms(last + datetime.timedelta(days=1)) - 1, "period": "1d", "vars": "credits"}
        answers = {}
        for by in ("stype", "etype"):
            for attempt in range(6):
                try:
                    answers[by] = get({**params, "groupby": f"username,{by}"})
                    break
                except Exception as e:
                    text = str(e)
                    # past the API's two years it answers "Error generating usage report" (June 2024, 9 December 2026):
                    # only then, and only at the oldest end, is the piece recorded as empty. "Too many requests" and
                    # every other error wait and try again, then stop the run (the piece is taken next run)
                    if "Error generating usage report" in text and (today - first).days >= KEEP_DAYS - CHUNK_DAYS:
                        log(f"usage {first}..{last}: past the API's reach; recorded as empty")
                        answers[by] = {"data": []}
                        break
                    if attempt == 5:
                        raise
                    time.sleep(60 if "Too many requests" in text else 15)
        s, e = usage_rows(answers["stype"], "stype"), usage_rows(answers["etype"], "etype")
        store_usage(con, first, last, s, e)
        done += 1
        rows += len(s) + len(e)
    log(f"usage: {done} piece(s) of up to {CHUNK_DAYS} days taken, {rows} rows, {round(time.time() - started)} s")
    return done


def parse_report(text):
    """A credit report's CSV: three header lines (Organization:, StartTime:, EndTime:, epoch seconds UTC), then one row
    per consumer (and app) with a column per service. Returns (start, end, [(consumer, app, service, credits)] nonzero)."""
    lines = text.splitlines()
    head = {}
    for line in lines[:3]:
        k, _, v = line.partition(":")
        head[k.strip().lower()] = v.strip()
    start = datetime.datetime.fromtimestamp(int(head["starttime"]), UTC).replace(tzinfo=None)
    end = datetime.datetime.fromtimestamp(int(head["endtime"]), UTC).replace(tzinfo=None)
    frame = pd.read_csv(io.StringIO("\n".join(lines[3:])), dtype={0: str, 1: str})
    who, app = frame.columns[0], frame.columns[1]
    out = []
    for r in frame.itertuples(index=False):
        for col, v in zip(frame.columns[2:], r[2:]):
            c = float(v) if pd.notna(v) else 0.0
            if c:
                out.append((str(r[0]), "" if pd.isna(r[1]) else str(r[1]), col, c))
    return start, end, out, (who, app)


def report_kind(keywords):
    k = next((x for x in keywords or [] if x.startswith(REPORT_KEY)), "")
    m = re.search(r"CREDITS\s+(\w+)", k)
    return m.group(1).lower() if m else ""


def take_reports(con, items, fetch, log=print):
    """items: [{id, title, modified, typeKeywords, description}]; fetch(item) -> the CSV text. Each report not taken
    yet, or modified since, replaces its earlier rows."""
    have = {i: m for i, m in con.execute("SELECT item_id, modified FROM CREDITS_Report").fetchall()}
    new = 0
    for it in items:
        if not any(str(k).startswith(REPORT_KEY) for k in it.get("typeKeywords") or []):
            continue
        if have.get(it["id"]) == it["modified"]:
            continue
        start, end, rows, _ = parse_report(fetch(it))
        gen = re.search(r"Generated at (\S+?)\.?$", it.get("description") or "")
        con.execute("BEGIN")
        try:
            con.execute("DELETE FROM CREDITS_Report WHERE item_id = ?", [it["id"]])
            con.execute("DELETE FROM CREDITS_ReportUsage WHERE item_id = ?", [it["id"]])
            con.execute("INSERT INTO CREDITS_Report VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        [it["id"], it.get("title"), report_kind(it.get("typeKeywords")), start, end, gen.group(1) if gen else None,
                         it["modified"], datetime.datetime.now(), len(rows)])
            if rows:
                con.executemany("INSERT INTO CREDITS_ReportUsage VALUES (?, ?, ?, ?, ?)", [(it["id"], *r) for r in rows])
            con.execute("COMMIT")
        except Exception:
            con.execute("ROLLBACK")
            raise
        new += 1
        log(f"report {it.get('title')}: {report_kind(it.get('typeKeywords'))} {start:%Y-%m-%d} to {end:%Y-%m-%d}, {len(rows)} rows")
    log(f"reports: {new} taken in, {len(items)} found")
    return new


def take_balance(con, props):
    s = props.get("subscriptionInfo") or {}
    exp = s.get("expDate")
    con.execute("INSERT INTO CREDITS_Balance VALUES (?, ?, ?, ?, ?)",
                [datetime.datetime.now(), s.get("availableCredits", props.get("availableCredits")), s.get("type"), s.get("state"),
                 datetime.datetime.fromtimestamp(exp / 1000, UTC).replace(tzinfo=None) if exp else None])
    return s.get("availableCredits", props.get("availableCredits"))


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--max-minutes", type=float, default=float(os.environ.get("AGOL_CREDITS_MINUTES") or 20),
                    help="cap on filling earlier days (default 20; 0: no cap); the newest days are always taken")
    ap.add_argument("--no-reports", action="store_true", help="skip the credit report items")
    args = ap.parse_args(argv)

    gis = db.agol_gis(timeout=300)
    url = f"{gis._portal.resturl}portals/{gis.properties.id}/usage"
    con = db.connect()
    try:
        ensure(con)
        bal = take_balance(con, gis.properties)
        print(f"balance: {bal:,.2f} credits" if bal is not None else "balance: not given")
        take_usage(con, lambda p: gis._con.get(url, {"f": "json", **p}), datetime.datetime.now(UTC).date(), args.max_minutes)
        owner = (os.environ.get("AGOL_CREDIT_REPORT_OWNER") or "").strip()
        if args.no_reports:
            print("reports: skipped (--no-reports)")
        elif not owner:
            print("reports: skipped (AGOL_CREDIT_REPORT_OWNER not set)")
        else:
            found = gis.content.advanced_search(query=f'owner:"{owner}" type:"Administrative Report"', max_items=1000, as_dict=True)["results"]
            with tempfile.TemporaryDirectory() as tmp:
                def fetch(it):
                    path = gis.content.get(it["id"]).download(save_path=tmp)
                    with open(path, encoding="utf-8-sig") as f:
                        return f.read()
                take_reports(con, [r for r in found if any(str(k).startswith(REPORT_KEY) for k in r.get("typeKeywords") or [])], fetch)
    finally:
        con.close()


if __name__ == "__main__":
    main()
