"""What every item in ArcGIS Online depends on, org-wide: AGOL_ItemDeps (kubernetes-config#279, #277; Dan, 8 December 2026, 2A).

Why: the delete gate "nobody current depends on it" (tools/delete_live.py) read dependencies only from the Lifeboat
sweep, which records them only for items with a Lifeboat copy that it has reached, and only by item id. A current
owner's map made after the backup, or one that uses a layer by its service address, was invisible to it. Measured on
owners 451-460 (135 items): the sweep's way found 66 links; this way found the same 66 and 71 more.

How (the catalog-lookup method of A. Charvin's article, measured against Esri's ItemGraph in #277):
  - every item whose data is a JSON definition (DEFINITION_TYPES): its /data, scanned for item ids that are in the
    nightly catalog, and for service addresses matched to a catalog item's address; no request per reference;
  - every service, form, map and app (RELATED_TYPES): one /relatedItems call (forward), the links ArcGIS Online
    registers itself (views, service definitions, forms);
  - an item is read again only when its "Date Modified" in the catalog changes (or its last read failed);
  - at most AGOL_AT_ONCE requests in flight (default 2: Dan, "a bit of parallel against AGOL"), read-only account;
  - --max-minutes caps a run (0: no cap); --stop-before HH:MM stops it at a time of day (a hand run: 06:15, before
    the 06:30 daily run). (the daily run: AGOL_DEPS_MINUTES, default 90). The first full build is about 117,000
    items at about 0.3 s each, 2 at once: some 10 hours, spread over about a week of daily runs, maps and apps first
    (about 75,000, the dependants the gate asks about: about 4 days). Each run saves as it goes.

Tables (main database; published to the site's copy):
  AGOL_ItemDeps      item_id, depends_on, via ("id" | "address" | "related"), read_at
  AGOL_ItemDepsRead  item_id, item_type, modified, read_at, status ("ok" | "error: ..." | "skipped: ..."), links

Usage: python tools/item_dependencies.py [--max-minutes 60] [--limit N]
"""
import argparse
import datetime
import json
import os
import re
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pandas as pd

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)
from dotenv import load_dotenv  # noqa: E402
load_dotenv(os.path.join(REPO, ".env"), override=True)
import agol_db as db  # noqa: E402
import agol_pg  # noqa: E402
import agol_pg_sync  # noqa: E402

from dependency_types import DEFINITION_TYPES, RELATED_TYPES  # noqa: E402  (the site reads them too)
MAX_BYTES = 20 * 1024 * 1024   # a definition larger than this is not read (an installer took 1,025 s: #280)
ITEM_ID = re.compile(r"\b[0-9a-f]{32}\b")
URL_RE = re.compile(r"https?://[^\s\"'<>\\]+", re.I)
TIMEOUT = 60
AT_ONCE = int(os.environ.get("AGOL_AT_ONCE") or 2)


def norm_url(u):
    """A service address as a key: lower case, https, no trailing slash, no layer number."""
    u = (u or "").strip().lower().replace("http://", "https://").rstrip("/")
    return re.sub(r"/(featureserver|mapserver|imageserver|vectortileserver|sceneserver)/\d+$", r"/\1", u)


def links_of(text, own_id, catalog, by_url):
    """[(item id, via)] an item's definition names: ids in the catalog, then service addresses matched to an item."""
    ids = {i for i in ITEM_ID.findall(text) if i in catalog and i != own_id}
    out = [(i, "id") for i in sorted(ids)]
    by_addr = {by_url[k] for k in (norm_url(u) for u in URL_RE.findall(text)) if k in by_url} - ids - {own_id}
    return out + [(i, "address") for i in sorted(by_addr)]


_local = threading.local()
# its tables copied into Postgres every 5 minutes while it runs, and at its end (kubernetes-config#289 phase 3, D-0180);
# the pipeline then copies whatever else changed. AGOL_ItemDeps is about 10 MB: a copy takes a few seconds.
DEPS_TABLES = ["AGOL_ItemDeps", "AGOL_ItemDepsRead", "AGOL_ItemDepsRuns"]
COPY_SECONDS = 300
LIVE_NAME = "item-dependencies-live.json"   # beside the site's database, so the site shows a run as it goes (Dan, 8 Dec 2026)


def live(**state):
    """Where this run is, for the site's Item dependencies page (written at the start, every 200 items and at the end):
    to the JSON file, and to Postgres where it is configured (agol_pg)."""
    state = {"at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), **state}
    try:
        path = os.environ.get("AGOL_DEPS_LIVE") or os.path.join(db.output_dir(), LIVE_NAME)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path + ".tmp", "w", encoding="utf-8") as f:
            json.dump(state, f)
        os.replace(path + ".tmp", path)
    except OSError:
        pass
    agol_pg.publish("item-dependencies", state)   # and to Postgres, which tells the site at once (#289 phase 2)


def session():
    """This thread's own sign-in (the library's session is not shared across threads)."""
    if getattr(_local, "gis", None) is None:
        _local.gis = db.agol_gis(timeout=TIMEOUT)
    return _local.gis


def read_one(row, catalog, by_url):
    """(item id, type, modified, status, [(depends_on, via)], seconds) for one catalog row. seconds: how long its
    requests took, kept for the write-up of the process (Dan, 8 December 2026: "keep track of how long everything takes")."""
    iid, typ, modified = row
    links, status, t0 = [], "ok", time.perf_counter()
    try:
        gis = session()
        base, token = gis._portal.resturl, gis._con.token
        if typ in DEFINITION_TYPES:
            r = gis._con._session.get(f"{base}content/items/{iid}/data", params={"f": "json", "token": token},
                                      timeout=TIMEOUT, stream=True)
            body, n = [], 0
            for chunk in r.iter_content(65536):
                n += len(chunk)
                if n > MAX_BYTES:
                    status = f"skipped: definition over {MAX_BYTES // 1048576} MB"
                    break
                body.append(chunk)
            r.close()
            if not status.startswith("skipped") and r.status_code == 200:
                links += links_of(b"".join(body).decode("utf-8", "replace"), iid, catalog, by_url)
            elif r.status_code != 200:
                status = f"error: definition HTTP {r.status_code}"
        if typ in RELATED_TYPES:
            j = gis._con._session.get(f"{base}content/items/{iid}/relatedItems",
                                      params={"f": "json", "direction": "forward", "token": token}, timeout=TIMEOUT).json()
            if isinstance(j, dict) and j.get("error"):
                if j["error"].get("code") != 400:   # 400: relationships not supported for this item; no links, not a failure
                    status = f"error: related {j['error'].get('code')}"
            else:
                seen = {d for d, _ in links}
                links += [(x["id"], "related") for x in (j.get("relatedItems") or [])
                          if x.get("id") and x["id"] != iid and x["id"] not in seen]
    except Exception as e:
        status = f"error: {type(e).__name__}: {str(e)[:150]}"
    return iid, typ, modified, status, links, round(time.perf_counter() - t0, 3)


def stop_time(now, max_minutes=0, stop_before=None, tz="America/Chicago"):
    """When to stop starting new items, and why: the time cap (0: none) or the clock time, whichever comes first. Work is
    saved every 200 items, so a stop loses nothing; the next run starts where this one stopped."""
    stops = []
    if max_minutes:
        stops.append((now + max_minutes * 60, "time cap"))
    if stop_before:
        from zoneinfo import ZoneInfo
        h, m = (int(x) for x in stop_before.split(":"))
        here = datetime.datetime.fromtimestamp(now, ZoneInfo(tz))
        at = here.replace(hour=h, minute=m, second=0, microsecond=0)
        if at <= here:
            at += datetime.timedelta(days=1)
        stops.append((at.timestamp(), f"stopped before {stop_before} for the daily run"))
    return min(stops) if stops else (float("inf"), "")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--max-minutes", type=float, default=90, help="stop starting new items after this long (saved as it goes); "
                    "0: no time cap, read until every new and changed item is read")
    ap.add_argument("--stop-before", metavar="HH:MM", help="stop starting new items at this time of day (America/Chicago), "
                    "so a hand run is out of the way of the 06:30 daily run, which needs the database")
    ap.add_argument("--limit", type=int, help="read at most this many items (tests)")
    args = ap.parse_args(argv)

    con = db.connect()
    con.execute("CREATE TABLE IF NOT EXISTS AGOL_ItemDeps (item_id VARCHAR, depends_on VARCHAR, via VARCHAR, read_at TIMESTAMP)")
    con.execute("CREATE TABLE IF NOT EXISTS AGOL_ItemDepsRead (item_id VARCHAR, item_type VARCHAR, modified TIMESTAMP, "
                "read_at TIMESTAMP, status VARCHAR, links INTEGER)")
    table = db.newest(con, "OrganizationItems_")
    if not table:
        raise SystemExit("no catalog (OrganizationItems_<date>) in the database; nothing read")
    rows = con.execute(f'SELECT "Item ID", "Item Type", "Item Url", "Date Modified" FROM {db.q(table)}').fetchall()
    catalog = {r[0] for r in rows}
    by_url = {norm_url(r[2]): r[0] for r in rows if r[2]}
    # items gone from the catalog: their rows go too
    con.execute(f'DELETE FROM AGOL_ItemDeps WHERE item_id NOT IN (SELECT "Item ID" FROM {db.q(table)})')
    con.execute(f'DELETE FROM AGOL_ItemDepsRead WHERE item_id NOT IN (SELECT "Item ID" FROM {db.q(table)})')
    done = {i: (m, s) for i, m, s in con.execute("SELECT item_id, modified, status FROM AGOL_ItemDepsRead").fetchall()}
    todo = [(i, t, m) for i, t, _, m in rows if (t in DEFINITION_TYPES or t in RELATED_TYPES)
            and (i not in done or done[i][0] != m or str(done[i][1]).startswith("error"))]
    # never read first, then changed ones; within each, maps, apps and other definitions before services (they are what
    # depends on a layer, which the delete gate asks), newest modified first (recent items are the ones in use)
    todo.sort(key=lambda r: (r[0] in done, r[1] not in DEFINITION_TYPES, -(r[2].timestamp() if r[2] else 0)))
    if args.limit:
        todo = todo[:args.limit]
    eligible = sum(1 for _, t, _, _ in rows if t in DEFINITION_TYPES or t in RELATED_TYPES)
    print(f"catalog {table}: {len(rows)} items, {eligible} to map; {len(todo)} to read this time (new or changed), "
          f"at most {AT_ONCE} at once, " + (f"for up to {args.max_minutes:g} minutes" if args.max_minutes else "until done")
          + (f", stopping before {args.stop_before}" if args.stop_before else ""), flush=True)

    con.execute("CREATE TABLE IF NOT EXISTS AGOL_ItemDepsRuns (started TIMESTAMP, finished TIMESTAMP, read INTEGER, errors INTEGER, "
                "links INTEGER, todo INTEGER, mapped INTEGER, eligible INTEGER, max_minutes DOUBLE, at_once INTEGER)")
    # timings for the write-up (Dan, 8 December 2026): each run is recorded from its start and updated every 200 items,
    # so a run that is stopped keeps its record; each item's seconds are in AGOL_ItemDepsRead.seconds
    for col, typ in (("run_id", "VARCHAR"), ("status", "VARCHAR"), ("last_word", "TIMESTAMP"), ("code_version", "VARCHAR"),
                     ("item_seconds", "DOUBLE")):
        con.execute(f"ALTER TABLE AGOL_ItemDepsRuns ADD COLUMN IF NOT EXISTS {col} {typ}")
    con.execute("ALTER TABLE AGOL_ItemDepsRead ADD COLUMN IF NOT EXISTS seconds DOUBLE")
    # a run still "running" in the record is one that was stopped: one writer at a time, so it is not this one
    con.execute("UPDATE AGOL_ItemDepsRuns SET status = 'stopped (no word after ' || strftime(last_word, '%Y-%m-%d %H:%M') || ')' "
                "WHERE status = 'running'")
    mapped0 = con.execute("SELECT COUNT(*) FROM AGOL_ItemDepsRead WHERE status NOT LIKE 'error%'").fetchone()[0]
    started = datetime.datetime.now()
    run_id = os.environ.get("AGOL_RUN_ID") or started.strftime("%Y%m%d-%H%M%S-dependencies")
    con.execute("INSERT INTO AGOL_ItemDepsRuns (started, read, errors, links, todo, mapped, eligible, max_minutes, at_once, run_id, "
                "status, last_word, code_version, item_seconds) VALUES (?, 0, 0, 0, ?, ?, ?, ?, ?, ?, 'running', ?, ?, 0)",
                [started, len(todo), mapped0, eligible, args.max_minutes, AT_ONCE, run_id, started, os.environ.get("AGOL_CODE_VERSION", "")])

    def record(status="running", finished=None):
        con.execute("UPDATE AGOL_ItemDepsRuns SET read = ?, errors = ?, links = ?, last_word = ?, status = ?, finished = ?, "
                    "item_seconds = ?, mapped = ? WHERE run_id = ? AND started = ?",
                    [n, errors, total_links, datetime.datetime.now(), status, finished, round(item_seconds, 1),
                     mapped0 + n - errors if finished is None else have_now(), run_id, started])

    def have_now():
        return con.execute("SELECT COUNT(*) FROM AGOL_ItemDepsRead WHERE status NOT LIKE 'error%'").fetchone()[0]
    t0 = time.time()
    stop_at, why_stop = stop_time(t0, args.max_minutes, args.stop_before)
    base = {"started": started.astimezone().isoformat(timespec="seconds"), "todo": len(todo), "eligible": eligible,
            "max_minutes": args.max_minutes, "at_once": AT_ONCE}
    live(state="running", read=0, errors=0, links=0, mapped=mapped0, **base)
    batch, n, errors, total_links, item_seconds = [], 0, 0, 0, 0.0
    # what this run has read so far, by item type and by kind of link: the site adds them to the published figures while
    # the run goes (Dan, 8 December 2026: "Why are none of the columns in the table being populated?")
    by_type, by_via = {}, {}
    copied_at = [time.time()]

    def save(results):
        if not results:
            return
        now = datetime.datetime.now()
        ids = [r[0] for r in results]
        con.execute("DELETE FROM AGOL_ItemDeps WHERE item_id IN (SELECT UNNEST(?))", [ids])
        con.execute("DELETE FROM AGOL_ItemDepsRead WHERE item_id IN (SELECT UNNEST(?))", [ids])
        deps = [(i, d, via, now) for i, _, _, s, links, _ in results for d, via in links]
        if deps:
            db.write(con, "AGOL_ItemDeps", pd.DataFrame(deps, columns=["item_id", "depends_on", "via", "read_at"]), mode="append")
        db.write(con, "AGOL_ItemDepsRead", pd.DataFrame([(i, t, m, now, s, len(links), sec) for i, t, m, s, links, sec in results],
                 columns=["item_id", "item_type", "modified", "read_at", "status", "links", "seconds"]), mode="append",
                 types={"modified": "TIMESTAMP", "read_at": "TIMESTAMP", "seconds": "DOUBLE"})

    with ThreadPoolExecutor(max_workers=AT_ONCE, thread_name_prefix="deps") as pool:
        it = iter(todo)
        running = set()
        while True:
            while len(running) < AT_ONCE * 2 and time.time() < stop_at:
                nxt = next(it, None)
                if nxt is None:
                    break
                running.add(pool.submit(read_one, nxt, catalog, by_url))
            if not running:
                break
            finished = [f for f in list(running) if f.done()]
            if not finished:
                time.sleep(0.05)
                continue
            for f in finished:
                running.discard(f)
                r = f.result()
                batch.append(r)
                n += 1
                errors += r[3].startswith("error")
                total_links += len(r[4])
                item_seconds += r[5]
                c = by_type.setdefault(r[1], [0, 0, 0, 0])   # read, errors, links, too large: this run, for the site
                c[0] += 1
                c[1] += r[3].startswith("error")
                c[2] += len(r[4])
                c[3] += r[3].startswith("skipped")
                for _, v in r[4]:
                    by_via[v] = by_via.get(v, 0) + 1
            if len(batch) >= 200:
                save(batch)
                batch = []
                record()
                if time.time() - copied_at[0] >= COPY_SECONDS:   # its tables into Postgres as it goes (#289 phase 3)
                    agol_pg_sync.sync(con, only=DEPS_TABLES)
                    copied_at[0] = time.time()
                print(f"  {n} of {len(todo)} read ({errors} errors, {total_links} links), {(time.time() - t0) / 60:.1f} min", flush=True)
                live(state="running", read=n, errors=errors, links=total_links, mapped=mapped0 + n - errors, by_type=by_type,
                     by_via=by_via, **base)
    save(batch)
    have = con.execute("SELECT COUNT(*) FROM AGOL_ItemDepsRead WHERE status NOT LIKE 'error%'").fetchone()[0]
    record("finished" if n >= len(todo) else f"paused ({why_stop})", datetime.datetime.now())
    live(state="finished" if n >= len(todo) else f"paused ({why_stop})", read=n, errors=errors, links=total_links, mapped=have, by_type=by_type, by_via=by_via,
         finished=datetime.datetime.now().astimezone().isoformat(timespec="seconds"), **base)
    print(f"read {n} items this time ({errors} errors, {total_links} links) in {(time.time() - t0) / 60:.1f} min; "
          f"read {have} of {eligible} ({100 * have / max(1, eligible):.1f}%)"
          + ("; the rest next run" if n < len(todo) else ""), flush=True)
    agol_pg_sync.sync(con, only=DEPS_TABLES)
    con.close()


if __name__ == "__main__":
    main()
