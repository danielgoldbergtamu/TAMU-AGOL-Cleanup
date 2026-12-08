"""Read-only check that ArcGIS Online items are in the Lifeboat backup, complete and usable as they were.

Why: nothing with content is deleted from ArcGIS Online before its Lifeboat copy is shown to be correct
(docs/backup-check-plan.md). Backup My Org keeps the original item ids, so items are matched by id.

For each ArcGIS Online item created in the chosen years, it checks the Lifeboat copy:
  found        an item with the same id is in the Lifeboat
  type         same item type
  owner        same owner, and that account exists in the Lifeboat
  sharing      same sharing level (private, organization, public)
  groups       every group it is shared with exists in the Lifeboat (by id, else title and owner), its owner has a
               Lifeboat account, and the copy is shared with it. Members without a Lifeboat account are a warning,
               not a failure (decided 7 December 2026: nobody uses the Lifeboat; anything needed is restored to
               ArcGIS Online, and the members to restore are recorded from ArcGIS Online in AGOL_Group)
  structure    feature services: same layers and tables, fields (name and type), geometry type, spatial reference
  counts       feature services: same number of features and of attachments in every layer and table
  files        file items: same size
  dependencies every item id its definition refers to is in the Lifeboat, and no URL in the copy points at
               ArcGIS Online (kept as a failure, 7 December 2026: "nothing in lifeboat should point at AGOL. If it
               does, it means the backup did not work properly")
  usable       feature services: the first features (by object id) read from the copy equal the original's
  unchanged    the original was not modified after the copy was made
Each item also gets warnings for the review page: public, delete protection, content status, sync, and use by
field or survey apps (kinds of use the item dependencies cannot see).

Results go to their own database (default data/lifeboat-check.duckdb, never committed):
  LIFEBOAT_Items     the Lifeboat's item list, one row per item per run
  LIFEBOAT_Copy      what was read from each Lifeboat copy (layers, counts, sample, sharing, references), read
                     once: the backup is not run again, so a copy is read again only if its modified time changes
  LIFEBOAT_Group     each Lifeboat group's members, read once
  AGOL_Group         each ArcGIS Online group an item is shared with: title, owner, access, members; one row per
                     group per run (the review page shows who can still use an item, from these)
  LIFEBOAT_Check     one row per item per check, written as each item is checked (a stopped run loses nothing);
                     the newest counts
  LIFEBOAT_Runs      one row per run, with the time each step took
  LIFEBOAT_GroupCheck   each ArcGIS Online group read in a run, with its Lifeboat counterpart (id, address, owner,
                     members) and the members missing there
  LIFEBOAT_AccountCheck with --owners: each owner's account, its Lifeboat account and profile address, its items in
                     these years and how many are confirmed, and the groups it owns and their Lifeboat counterparts
Every check, group check and account check keeps its evidence (check version 11, kubernetes-config#236: Dan asked for
"an audit trail of how we determined that something was backed up"): the values compared on both sides, both
addresses, the Lifeboat ids of groups and dependencies, the code version and the two read-only accounts used, as JSON
with its SHA-256, so a stored copy can be shown to be unaltered.
An item is checked again only when its ArcGIS Online or Lifeboat modified time, or CHECK_VERSION, changed; otherwise
its last result stands. --recheck checks every item again.

Signs in to ArcGIS Online as the read-only service account and to the Lifeboat as its read-only account
(LIFEBOAT_URL, LIFEBOAT_USERNAME, LIFEBOAT_PASSWORD in .env), and refuses unless both can only view.
LIFEBOAT_ADDRESS (optional) is the Lifeboat's IP address, for where its name does not resolve: the cluster's DNS does
not know the campus-internal name (7 December 2026), so the name is mapped to the address in this process only.
Reads only; changes nothing in either portal.

Usage (ArcGIS Pro clone Python):
    python tools/lifeboat_check.py --from-year 2010 --to-year 2013
    python tools/lifeboat_check.py --items <item id>,<item id>        # given items, any year (the restore test)
    python tools/lifeboat_check.py --owners <account>                 # one account, every year, with its account check
    --workers N (or LIFEBOAT_WORKERS; default 8): items checked N at a time, each worker with its own two sign-ins.
    ArcGIS Online is still asked one request at a time, whatever N is (Dan, 7 December 2026: "We cannot slam AGOL
    with parallel queries since they will ban us, but we can slam the lifeboat server"): every request to an
    arcgis.com address passes one gate (AGOL_AT_ONCE, default 2: Dan then allowed "a bit of parallel against AGOL,
    just not full blown"). The workers overlap the Lifeboat's requests with
    ArcGIS Online's and with each other.

Nothing is asked twice (Dan, 7 December 2026: "If there are any duplicate queries at all, we are doing it wrong";
kubernetes-config#256, #260): an item's size and content status come from the search that listed it (reading them
from the library's Item fetched the item, its owner and the organization's roles again, for every item); the
Lifeboat's item and group lists are read once and kept for LIST_MAX_AGE (an item copied since is looked up by id);
group members and whether an item is this organization's are kept in the database (ArcGIS Online group members for
AGOL_GROUP_MAX_AGE); and each answer is fetched by one worker only, the others waiting for it.
"""
import argparse
import collections
import datetime
import hashlib
import json
import os
import re
import sys
import threading
import time
import warnings
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agol_db as db  # noqa: E402
import agol_pg  # noqa: E402

warnings.filterwarnings("ignore", category=DeprecationWarning)
FULL_CHECK_VERSION = 11   # 11: full evidence on every check, passed or not (7 Dec 2026, kubernetes-config#236); 10: owner substituted (7 Dec 2026; only items that failed the owner test are checked again); 9: group members a note, group owner required; 8: the Lifeboat list read past 10,000 items (7 Dec 2026). Raise when a test changes, so every item is checked again
CHECK_VERSION = FULL_CHECK_VERSION   # this run's: negative with --no-layer-checks (main)
TESTS = ["found", "type", "owner", "sharing", "groups", "structure", "counts", "files", "dependencies", "usable", "unchanged"]
FILE_TYPES = {"PDF", "Shapefile", "File Geodatabase", "CSV", "Microsoft Excel", "Microsoft Word", "Microsoft Powerpoint",
              "Image", "KML", "GeoJson", "Service Definition", "Mobile Map Package", "Map Package", "Layer Package",
              "Tile Package", "Vector Tile Package", "Scene Package", "Code Attachment", "Report Template",
              "Project Package", "Geoprocessing Package", "Locator Package", "Desktop Application", "ZIP", "Visio Document"}
FIELD_USE = ("Survey123", "Collector", "FieldMaps", "Field Maps", "QuickCapture", "Workforce", "Form")
# Items whose data is a file, not a JSON definition, beyond FILE_TYPES: reading their "definition" downloads the file
# (8 December 2026: a 74 MB Native Application Installer took 1,025 s, and is the likely cause of the sweep's hangs on
# owners 451-475). And no definition is read past DEFINITION_MAX_BYTES (the item's listed size), whatever its type.
BINARY_TYPES = {"Native Application Installer", "Native Application", "Native Application Template", "Map Document", "Map Template",
                "Desktop Application Template", "Windows Mobile Package", "Explorer Map", "Explorer Layer", "Published Map",
                "ArcPad Package", "Workflow Manager Package", "Pro Map", "Layout", "Image Collection", "Raster function template",
                "Deep Learning Package", "Insights Workbook Package", "Geoprocessing Sample", "Basemap Package", "SQLite Geodatabase",
                "AppBuilder Extension", "Operations Dashboard Add In", "Add In", "Mobile Application", "Mobile Scene Package"}
DEFINITION_MAX_BYTES = 20 * 1024 * 1024
# The layer checks of a feature service (its layers' structure, feature and attachment counts, and first features, on
# both portals: the "structure", "counts" and "usable" tests). --no-layer-checks turns them off (Dan, 8 December 2026:
# for the recheck just before a delete of ancient accounts whose owners cannot sign in any more, whose layers cannot
# have changed since the sweep checked them in full). The other tests still run, "unchanged" among them (the item not
# modified after the copy was made). Such a check is recorded with its own check version, so it is never reused as a
# full one.
LAYER_CHECKS = True
AGOL_HOST = re.compile(r"https?://[^/\s\"']*arcgis\.com/[^\s\"']*", re.I)
ITEM_ID = re.compile(r"\b[0-9a-f]{32}\b")
SAMPLE = 5   # features compared per layer
SKIP_FIELDS = {"globalid", "created_date", "last_edited_date", "creationdate", "editdate", "created_user", "last_edited_user",
               "creator", "editor", "shape__area", "shape__length"}
# fields the Lifeboat adds that ArcGIS Online does not show: a copy may have these as well, never fewer fields
SYSTEM_FIELDS = {"globalid", "shape__area", "shape__length"}


# An item may take this long to read (both portals); after it, every further request for it is refused at once and the
# item is recorded as failed, "too slow to check" (#277, Dan 1A, 8 December 2026). The slowest normal item measured took
# 155 s; one map service took 1,443 s.
ITEM_BUDGET_SECONDS = 180
_budget = threading.local()


class TooSlow(Exception):
    pass


class Timer:
    """Seconds spent in each step, for the run's summary (8 November 2026, Dan asked what takes the time)."""
    def __init__(self):
        self.s = collections.Counter()
        self.lock = threading.Lock()

    def __call__(self, step, fn, *a, **k):
        deadline = getattr(_budget, "deadline", None)
        if deadline is not None and time.perf_counter() > deadline:
            _budget.hit = True
            raise TooSlow(f"over the {ITEM_BUDGET_SECONDS} s an item may take; not read: {step}")
        t = time.perf_counter()
        try:
            return fn(*a, **k)
        finally:
            with self.lock:   # with workers, the seconds of all of them added up
                self.s[step] += time.perf_counter() - t


T = Timer()


def lifeboat_gis():
    """Signs in to the Lifeboat as its read-only account, and refuses unless it can only view."""
    from arcgis.gis import GIS
    url, user, password = (os.environ.get(k) for k in ("LIFEBOAT_URL", "LIFEBOAT_USERNAME", "LIFEBOAT_PASSWORD"))
    if not (url and user and password):
        raise SystemExit("REFUSED: LIFEBOAT_URL, LIFEBOAT_USERNAME and LIFEBOAT_PASSWORD are not set (.env beside "
                         "agol_db.py). Nothing was read.")
    address = os.environ.get("LIFEBOAT_ADDRESS", "").strip()
    if address:   # the name, mapped to its address for this process only (certificates are still checked by name)
        import socket
        import urllib.parse
        host, original = urllib.parse.urlparse(url).hostname, socket.getaddrinfo
        if getattr(socket.getaddrinfo, "lifeboat_host", None) != host:
            def getaddrinfo(name, *a, **k):
                return original(address if name == host else name, *a, **k)
            getaddrinfo.lifeboat_host = host
            socket.getaddrinfo = getaddrinfo
    gis = GIS(url, user, password, timeout=REQUEST_TIMEOUT)
    me = db.check_read_only(gis)
    print(f"connected to the Lifeboat as {me.username} (read-only: {len(me.privileges)} view privileges, checked)")
    return gis


REQUEST_TIMEOUT = 60   # seconds per request: an item whose service never answers is recorded as failed, not waited on
# No item finishing for this long means the workers are stuck past every request timeout (the sweep sat 10 hours on
# owners 451-475 on 7-8 December 2026, all workers stuck before the first item finished). The process then prints
# every thread's stack, records the items under way as "did not finish" and exits, so the sweep's pod restarts and
# carries on (unchanged items are reused). 5 minutes (Dan, 8 December 2026, 2A; 20 at first): a normal batch finishes
# several items a second, and the per-item budget stops a slow item at 3 minutes.
STALL_SECONDS = 5 * 60
HEARTBEAT_SECONDS = 30
_beat_at = [0.0]


def beat(force=False, **state):
    """Where the sweep is, now, for the site: a small JSON file at $LIFEBOAT_HEARTBEAT (on the site's volume, so the
    site reads it live, with no hand-over). Written at most every HEARTBEAT_SECONDS unless forced; never fails a run.
    The site calls the sweep stalled when the file is older than its state allows (kubernetes-config, 8 December 2026,
    after a night lost to a hang: 1A). Also saved to Postgres where it is configured (agol_pg; #289 phase 2)."""
    path = os.environ.get("LIFEBOAT_HEARTBEAT")
    if not (path or agol_pg.configured()) or (not force and time.time() - _beat_at[0] < HEARTBEAT_SECONDS):
        return
    _beat_at[0] = time.time()
    state = {"at": datetime.datetime.now().astimezone().isoformat(timespec="seconds"), "pid": os.getpid(), **state}
    if path:
        try:
            tmp = path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(state, f)
            os.replace(tmp, path)
        except OSError:
            pass
    agol_pg.publish("lifeboat-sweep", state)   # and to Postgres, which tells the site at once (#289 phase 2)
SEARCH_LIMIT = 10000   # a portal search returns at most this many results, however it is paged


def search_all(gis, query, start=0, end=None, as_dict=False):
    """Every item a search finds, past the portal's 10,000-result limit: the creation-time range is halved until each
    part is under the limit (7 December 2026: the Lifeboat passed 10,000 items, and its list was silently cut there,
    so items it held were reported missing; ArcGIS Online years since 2018 are over it too)."""
    end = end if end is not None else int(time.time() * 1000) + 86400000
    q_ = f"{query} AND created:[{start:019d} TO {end:019d}]"
    total = _search_page(gis, q_, 1, 0)["total"]
    if total >= SEARCH_LIMIT and end > start:
        mid = (start + end) // 2
        return search_all(gis, query, start, mid, as_dict) + search_all(gis, query, mid + 1, end, as_dict)
    # Read page by page, one request at a time. advanced_search(max_items=-1) reads pages from several threads, and the
    # arcgis library (2.4.2) turns certificate checking off on its shared connection for its own token requests, so
    # pages sent at that moment went out unverified (the InsecureRequestWarnings, 7 December 2026).
    # And a count that changes while the list is read (copies arriving in the Lifeboat: 6,885 of 6,886 on 7 December
    # 2026 stopped a live run) is read again, up to 3 times, before the check gives up.
    for attempt in range(3):
        found, s = [], 1
        while s > 0:
            page = _search_page(gis, q_, s, 100)
            found += page.get("results", [])
            s = page.get("nextStart", -1)
        again = _search_page(gis, q_, 1, 0)["total"]
        if again == total and len({r["id"] for r in found}) == len(found) == total:
            break
        total = again
    else:
        raise RuntimeError(f"search returned {len(found)} of {total} items ({q_}), three times; nothing was checked")
    if as_dict:
        return found
    return [as_item(gis, r) for r in found]


def as_item(gis, rec):
    """An Item from a search record, the record kept: reading size or content status from the Item itself fetches the
    item again, with its owner's profile and the organization's roles (3 requests, 0.47 s an item; #260)."""
    from arcgis.gis import Item
    it = Item(gis, rec["id"], rec)
    it._rec = rec
    return it


LIST_MAX_AGE = 6 * 3600            # seconds the Lifeboat's item and group lists are kept between runs (the sweep)
AGOL_GROUP_MAX_AGE = 24 * 3600     # seconds an ArcGIS Online group's members, once read, are used again
_lists = {}                        # the Lifeboat lists, kept in this process (the sweep calls main() batch after batch)
_flight = {}                       # key -> lock: one fetch per answer, the other workers wait for it
_flight_lock = threading.Lock()


def once(cache, key, fn):
    """cache[key], fetched by fn() if missing, and by one thread only."""
    if key in cache:
        return cache[key]
    with _flight_lock:
        lock = _flight.setdefault((id(cache), key), threading.Lock())
    with lock:
        if key not in cache:
            cache[key] = fn()
    return cache[key]


def group_members(gis, gid):
    """A group's members (owner, admins and users, lower case): one request, on the caller's connection."""
    r = gis._con.get(f"{gis._portal.resturl}community/groups/{gid}/users", {"f": "json"})
    if r.get("error"):
        raise RuntimeError(r["error"].get("message"))
    return sorted({u.lower() for u in [r.get("owner")] + r.get("admins", []) + r.get("users", []) if u})


AGOL_AT_ONCE = int(os.environ.get("AGOL_AT_ONCE") or 2)   # requests to ArcGIS Online in flight at once (Dan: "a bit of parallel")
_agol_gate = threading.BoundedSemaphore(AGOL_AT_ONCE)


def _gate_agol_requests():
    """Every request to an arcgis.com address, from any thread, waits for the gate; the Lifeboat's do not."""
    import urllib.parse
    import requests
    if getattr(requests.Session.send, "agol_gated", False):
        return
    send = requests.Session.send

    def gated(self, request, **kw):
        host = (urllib.parse.urlparse(request.url).hostname or "").lower()
        if host == "arcgis.com" or host.endswith(".arcgis.com"):
            with _agol_gate:
                return send(self, request, **kw)
        return send(self, request, **kw)
    gated.agol_gated = True
    requests.Session.send = gated


_gate_agol_requests()
_local = threading.local()
SIGN_IN_AGE = 3000   # seconds: each thread signs in again after this (both read-only checks again)
_pools = {}


def worker_gis():
    """(ArcGIS Online, Lifeboat) for this thread, signed in once and kept: a connection of its own, since the arcgis
    library's shared session is not safe across threads (260485c). Kept across runs, so the sweep does not sign in again
    for every batch."""
    if time.time() - getattr(_local, "at", 0) > SIGN_IN_AGE:
        _local.agol, _local.lb, _local.at = db.agol_gis(timeout=REQUEST_TIMEOUT), lifeboat_gis(), time.time()
    return _local.agol, _local.lb


def pool(n):
    """A pool of n worker threads, kept for the process (their sign-ins with them)."""
    if n not in _pools:
        _pools[n] = ThreadPoolExecutor(max_workers=n, thread_name_prefix="check")
    return _pools[n]


def _search_page(gis, q_, start, num):
    """One page of a portal search (REST), sorted by creation so pages do not shift as items arrive."""
    return gis._con.post(f"{gis._portal.resturl}search", {"q": q_, "start": start, "num": num, "sortField": "created",
                                                          "sortOrder": "asc", "f": "json"})


def code_version():
    """The code that ran: the image's git sha (AGOL_CODE_VERSION, set when the image is built), else this checkout's."""
    v = os.environ.get("AGOL_CODE_VERSION", "")
    if not v:
        try:
            import subprocess
            v = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=os.path.dirname(os.path.abspath(__file__)),
                               capture_output=True, text=True, timeout=10).stdout.strip()
        except Exception:
            v = ""
    return v or "unknown"


def sealed(evidence):
    """(evidence as JSON, its SHA-256): the text stored, and the hash that shows it unaltered."""
    text = json.dumps(evidence, sort_keys=True, default=str)
    return text, hashlib.sha256(text.encode("utf-8")).hexdigest()


def ms_date(ms):
    return datetime.datetime.fromtimestamp(ms / 1000, datetime.timezone.utc).replace(tzinfo=None) if ms else None


def err(e):
    return f"error: {e}"[:200]


def sharing_of(item):
    """('private' | 'org' | 'public', [group ids])."""
    level = {"shared": "private"}.get(item.access or "private", item.access or "private")
    # one request (content/items/<id>/groups): the library's sharing manager took about 7 s an item (8 November 2026)
    r = item._gis._con.get(f"{item._gis._portal.resturl}content/items/{item.id}/groups")
    groups = sorted({g["id"] for k in ("admin", "member", "other") for g in r.get(k, [])})
    return level, groups


def members_of(group):
    m = group.get_members()
    return sorted({u.lower() for u in [m.get("owner")] + m.get("admins", []) + m.get("users", []) if u})


def layer_facts(layer):
    """What one layer or table is: structure, counts and its first features."""
    p = layer.properties
    sr = (p.get("extent") or {}).get("spatialReference", {})
    oid = p.get("objectIdField") or "objectid"
    out = {"name": p.get("name"), "geometry": p.get("geometryType"), "sr": sr.get("latestWkid") or sr.get("wkid"),
           "fields": sorted([f["name"].lower(), f["type"]] for f in p.get("fields", [])),
           "sync": "Sync" in str(p.get("capabilities", ""))}
    try:
        out["features"] = T("feature counts", layer.query, where="1=1", return_count_only=True)
    except Exception as e:
        out["features"] = err(e)
    if p.get("hasAttachments"):
        try:   # one request for the attachment list of the whole layer (returnCountOnly is not honoured)
            r = T("attachment counts", layer._con.post, layer.url + "/queryAttachments",
                  {"definitionExpression": "1=1", "returnUrl": "false", "f": "json"})
            out["attachments"] = sum(len(g.get("attachmentInfos", [])) for g in r.get("attachmentGroups", []))
        except Exception as e:
            out["attachments"] = err(e)
    if isinstance(out["features"], int) and out["features"]:
        try:
            fs = T("feature samples", layer.query, where="1=1", out_fields="*", return_geometry=True,
                   order_by_fields=oid, result_record_count=SAMPLE)
            out["sample"] = [[{k.lower(): v for k, v in f.attributes.items() if k.lower() not in SKIP_FIELDS},
                              re.sub(r"(\d+\.\d{6})\d+", r"\1", json.dumps(f.geometry, sort_keys=True))[:2000] if f.geometry else ""]
                             for f in fs.features[:SAMPLE]]
        except Exception as e:
            out["sample"] = err(e)
    return out


def item_facts(item):
    """Everything the tests compare, read from one item (either portal)."""
    rec = getattr(item, "_rec", None)   # the search record, when the item came from a search (#260)
    f = {"type": item.type, "owner": item.owner, "size": rec.get("size") if rec else item.size, "created": item.created,
         "modified": item.modified, "keywords": item.typeKeywords or [], "protected": bool(getattr(item, "protected", False)),
         "content_status": (rec.get("contentStatus") if rec else getattr(item, "content_status", "")) or ""}
    f["access"], f["groups"] = T("sharing", sharing_of, item)
    data = None
    if item.type not in FILE_TYPES and item.type not in BINARY_TYPES and (f["size"] or 0) <= DEFINITION_MAX_BYTES:
        # a file item's data is the file itself, downloaded (took most of the time); see BINARY_TYPES
        try:
            data = T("definitions", item.get_data, try_json=True)
        except Exception:
            data = None
    text = (json.dumps(data) if isinstance(data, (dict, list)) else (data if isinstance(data, str) else "")) + " " + (item.url or "")
    f["refs"] = sorted(set(ITEM_ID.findall(text)) - {item.id})
    f["agol_urls"] = sorted(set(m.group(0) for m in AGOL_HOST.finditer(text)))[:20]
    if item.type in ("Feature Service", "Feature Layer") and LAYER_CHECKS:
        try:
            parts = T("layer lists", lambda: [("layer", l) for l in (item.layers or [])] + [("table", t) for t in (item.tables or [])])
            f["layers"] = [[k, T("layer structure", lambda x=x: x.properties) and layer_facts(x)] for k, x in parts]
        except Exception as e:
            f["layers"] = err(e)
    return f


NUMBER = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")


def same_sample(sa, sl):
    """The first features of a layer, original and copy, are the same: same attributes (leaving out fields the
    system writes) and the same geometry within the data store's precision (the Lifeboat stores coordinates a
    fraction of a millimetre, or a millionth of a degree, apart from ArcGIS Online)."""
    if not (isinstance(sa, list) and isinstance(sl, list)) or len(sa) != len(sl):
        return False
    for (aa, ag), (la, lg) in zip(sa, sl):
        drop = lambda d: {k: v for k, v in d.items() if k not in SKIP_FIELDS}
        if drop(aa) != drop(la):
            return False
        an, ln = [float(x) for x in NUMBER.findall(ag)], [float(x) for x in NUMBER.findall(lg)]
        if len(an) != len(ln) or any(abs(x - y) > max(2e-6, 2e-9 * abs(x)) for x, y in zip(an, ln)):
            return False
    return True


def compare(a, l, a_groups, lb_group, lb_by_key, lb_items, lb_user, ours):
    """The tests, from the facts of the ArcGIS Online item a and its Lifeboat copy l (or None)."""
    t, d, w = {k: None for k in TESTS}, {}, []
    if a["access"] == "public":
        w.append("public: may be used outside ArcGIS Online")
    if a["protected"]:
        w.append("delete protection is on")
    if a["content_status"]:
        w.append(f"content status: {a['content_status']}")
    if any(m in k for k in a["keywords"] for m in FIELD_USE):
        w.append("used by a field or survey app")
    if isinstance(a.get("layers"), list) and any(x[1].get("sync") for x in a["layers"]):
        w.append("sync is on: mobile devices may hold copies")
    t["found"] = l is not None
    if l is None:
        return t, d, w
    t["type"] = a["type"] == l["type"]
    exists = lb_user(l["owner"])
    # The backup gave items whose owner has no Lifeboat account to a default account (the backup team, 7 December 2026:
    # "items without a valid owner user in LB were set with your account as a default"). Such a copy is complete; its
    # real owner is the ArcGIS Online one, recorded here. The maintainer decided (3A) it passes the owner test, flagged.
    same = a["owner"].lower() == l["owner"].lower()
    substituted = not same and exists and not lb_user(a["owner"])
    t["owner"] = (same and exists) or substituted
    if substituted:
        d["owner_substituted"] = l["owner"]
        w.append(f"owner substituted: held in the Lifeboat under {l['owner']}, as {a['owner']} has no Lifeboat account")
    elif not t["owner"]:
        d["owner"] = f"ArcGIS Online {a['owner']}, Lifeboat {l['owner']}" + ("" if exists else " (no such Lifeboat user)")
    t["sharing"] = a["access"] == l["access"]
    if not t["sharing"]:
        d["sharing"] = f"ArcGIS Online {a['access']}, Lifeboat {l['access']}"
    bad = []
    for gid in a["groups"]:
        ag = a_groups.get(gid)
        lid = gid if lb_group(gid) is not None else (lb_by_key.get((ag["title"].lower(), ag["owner"].lower())) if ag else None)
        lg = lb_group(lid) if lid else None
        name = ag["title"] if ag else gid
        if lg is None:
            bad.append(f"group {name}: not in the Lifeboat")
            continue
        if lid not in l["groups"]:
            bad.append(f"group {name}: the copy is not shared with it")
        if ag and ag.get("owner") and not lb_user(ag["owner"]):
            bad.append(f"group {name}: its owner has no Lifeboat account")
        if ag and isinstance(ag.get("members"), list) and isinstance(lg, list):
            missing = set(ag["members"]) - set(lg)
            if missing:   # a note only (7 December 2026): the members are recorded from ArcGIS Online for a restore
                w.append(f"group {name}: {len(missing)} of {len(ag['members'])} members have no Lifeboat account (recorded from ArcGIS Online)")
    t["groups"] = not bad
    if bad:
        d["groups"] = bad
    if "layers" in a:
        al, ll = a.get("layers"), l.get("layers")
        if not (isinstance(al, list) and isinstance(ll, list)):
            t["structure"] = t["counts"] = t["usable"] = False
            d["layers"] = {"agol": al if isinstance(al, str) else "", "lifeboat": ll if isinstance(ll, str) else "missing"}
        else:
            shape = lambda xs: [(k, x["name"], x["geometry"], x["sr"]) for k, x in xs]
            fields_ok = all({tuple(f) for f in ax["fields"]} <= {tuple(f) for f in lx["fields"]}
                            and {f[0] for f in lx["fields"]} - {f[0] for f in ax["fields"]} <= SYSTEM_FIELDS
                            for (_, ax), (_, lx) in zip(al, ll))
            t["structure"] = shape(al) == shape(ll) and fields_ok
            counts, usable, rows = len(al) == len(ll), True, []
            for (k, ax), (_, lx) in zip(al, ll):
                row = {"layer": ax["name"], "features": [ax.get("features"), lx.get("features")]}
                if ax.get("features") != lx.get("features") or isinstance(ax.get("features"), str):
                    counts = False
                if "attachments" in ax:
                    row["attachments"] = [ax["attachments"], lx.get("attachments")]
                    if ax["attachments"] != lx.get("attachments") or isinstance(ax["attachments"], str):
                        counts = False
                if "sample" in ax and not same_sample(ax["sample"], lx.get("sample")):
                    usable = False
                    row["sample"] = "differs" if isinstance(ax.get("sample"), list) and isinstance(lx.get("sample"), list) else "could not be read"
                rows.append(row)
            t["counts"], t["usable"] = counts, usable and bool(ll)
            d["layers"] = rows
            if not t["structure"]:
                d["structure"] = {"agol": [(k, x["name"], x["geometry"], len(x["fields"]), x["sr"]) for k, x in al],
                                  "lifeboat": [(k, x["name"], x["geometry"], len(x["fields"]), x["sr"]) for k, x in ll]}
    elif a["type"] in FILE_TYPES:
        t["files"] = a["size"] == l["size"]
        if not t["files"]:
            d["files"] = f"ArcGIS Online {a['size']} bytes, Lifeboat {l['size']} bytes"
    # only references to this organization's items and services count: Esri's basemaps, symbols and Living Atlas
    # layers stay where they are (8 November 2026: most "links back" were static.arcgis.com)
    missing = [i for i in a["refs"] if ours["item"](i) and i not in lb_items]
    own_urls = [u for u in l["agol_urls"] if ours["url"](u)]
    t["dependencies"] = not missing and not own_urls
    if missing:
        d["dependencies_missing"] = missing
    if own_urls:
        d["points_at_agol"] = own_urls
    d["depends_on"] = [i for i in a["refs"] if ours["item"](i)]   # this organization's items only
    t["unchanged"] = (a["modified"] or 0) <= (l["created"] or 0)
    if not t["unchanged"]:
        d["unchanged"] = f"modified in ArcGIS Online {ms_date(a['modified'])}, after the copy was made {ms_date(l['created'])}"
    return t, d, w


# LIFEBOAT_Runs: what each run was given and how it ended, for the write-up of the process (Dan, 8 December 2026: "We
# need to keep track of how long everything takes to run for the paper, especially the dependency graph and the backup
# checks"). Each item's own seconds are in LIFEBOAT_Check.seconds; each step's in LIFEBOAT_Runs.timing.
RUNS_TYPES = {"batch": "VARCHAR", "queue_size": "INTEGER", "at_once": "INTEGER", "workers": "INTEGER", "code_version": "VARCHAR",
              "outcome": "VARCHAR", "passed": "INTEGER", "carried_forward": "INTEGER"}


def runs_columns(con):
    """Older databases lack the newer LIFEBOAT_Runs columns (batch and queue_size: 7 December 2026; the rest: 8 December)."""
    if db.exists(con, "LIFEBOAT_Runs"):
        for col in ("batch", "queue_size", "at_once", "workers", "code_version", "outcome"):
            con.execute(f"ALTER TABLE LIFEBOAT_Runs ADD COLUMN IF NOT EXISTS {col} {RUNS_TYPES[col]}")


def run_facts(args, outcome):
    return {"at_once": AGOL_AT_ONCE, "workers": args.workers, "code_version": os.environ.get("AGOL_CODE_VERSION", ""),
            "outcome": outcome}


def main(argv=None):
    """Checks the years asked for; returns (run id, items checked this time, items in those years)."""
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--from-year", type=int, default=2000)
    ap.add_argument("--to-year", type=int, default=datetime.date.today().year)
    ap.add_argument("--db", default=os.path.join(db.SCRIPT_DIR, "data", "lifeboat-check.duckdb"))
    ap.add_argument("--recheck", action="store_true", help="check every item again, even unchanged ones")
    ap.add_argument("--no-layer-checks", action="store_true", help="skip feature services' layer structure, counts and first "
                                                                    "features (the recheck before deleting ancient accounts)")
    ap.add_argument("--owners", help="only these owners' items, comma-separated, checked in this order (the sweep's "
                                     "owner order, 7 December 2026)")
    ap.add_argument("--items", help="only these items, comma-separated ids, whatever their year (the restore test, "
                                    "kubernetes-config#241); no account check is written")
    ap.add_argument("--batch", help="the sweep's name for this run (owners-426-450, or a year), for the site's sweep page")
    ap.add_argument("--queue-size", type=int, help="the accounts in the sweep's owner order this pass")
    ap.add_argument("--workers", type=int, default=int(os.environ.get("LIFEBOAT_WORKERS") or 8),
                    help="items checked at a time, each worker with its own sign-ins (kubernetes-config#256)")
    args = ap.parse_args(argv)
    global LAYER_CHECKS, CHECK_VERSION
    LAYER_CHECKS = not args.no_layer_checks
    # a check without the layer checks is recorded under the negative version: never reused as (or by) a full check
    CHECK_VERSION = FULL_CHECK_VERSION if LAYER_CHECKS else -FULL_CHECK_VERSION
    if not LAYER_CHECKS:
        print("LAYER CHECKS OFF: feature services' structure, counts and first features are not compared this run")
    owners = [o.strip() for o in (args.owners or "").split(",") if o.strip()]
    only_items = [i.strip().lower() for i in (args.items or "").split(",") if i.strip()]
    if only_items and owners:
        raise SystemExit("--items and --owners cannot be used together. Nothing was read.")
    run_id = datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + "-lifeboat"
    T.s.clear()
    started = time.perf_counter()
    agol, lb_gis = T("sign-in", worker_gis)
    con = db.connect(path=args.db)
    dblock = threading.Lock()   # one connection, used by the workers for the stored answers and by this thread for rows
    now = datetime.datetime.now()

    # as plain records: an Item object reads its size with a request of its own (8 November 2026: saving the list
    # that way took one request per item). Read once and kept for LIST_MAX_AGE (#260: every batch of the sweep read
    # all 61,000 again); an item copied since is looked up by its id (lb_rec)
    kept = _lists.get(lb_gis.url)
    fresh = not kept or time.time() - kept["at"] > LIST_MAX_AGE
    if fresh:
        print("reading the Lifeboat's item and group lists ...")
        kept = _lists[lb_gis.url] = {"at": time.time(), "items": T("Lifeboat lists", search_all, lb_gis, f"orgid:{lb_gis.properties.id}", as_dict=True),
                                     "groups": T("Lifeboat lists", lb_gis.groups.search, query="*", max_groups=100000)}
    else:
        print(f"the Lifeboat's item and group lists, as read {(time.time() - kept['at']) / 60:.0f} min ago (items copied since are looked up by id)")
    lb_all, lb_group_list = kept["items"], kept["groups"]
    lb_items = {i["id"]: i for i in lb_all}
    lb_by_key = {(g.title.lower(), g.owner.lower()): g.id for g in lb_group_list}
    lb_group_obj = {g.id: g for g in lb_group_list}
    if fresh:   # the list as read, once (#260: the same 61,000 rows were added for every batch)
      db.write(con, "LIFEBOAT_Items", pd.DataFrame([{"run_id": run_id, "at": now, "item_id": i["id"], "title": i.get("title"), "type": i.get("type"),
                                                   "owner": i.get("owner"), "created": ms_date(i.get("created")), "modified": ms_date(i.get("modified")),
                                                   "access": i.get("access")} for i in lb_all]), mode="append")
    print(f"  {len(lb_items)} items, {len(lb_group_list)} groups")

    # what was read from the Lifeboat before: copies and group members, kept (the backup is not run again)
    con.execute("CREATE TABLE IF NOT EXISTS LIFEBOAT_Copy (item_id VARCHAR, modified BIGINT, read_at TIMESTAMP, facts VARCHAR)")
    con.execute("CREATE TABLE IF NOT EXISTS LIFEBOAT_Group (group_id VARCHAR, read_at TIMESTAMP, members VARCHAR)")
    copies = {(i, m): json.loads(f) for i, m, f in con.execute("SELECT item_id, modified, facts FROM LIFEBOAT_Copy").fetchall()}
    groups_read = {g: json.loads(m) for g, m in con.execute("SELECT group_id, members FROM LIFEBOAT_Group").fetchall()}

    def lb_copy(rec):
        """The Lifeboat copy's facts, read once ever (the backup does not change), from its list record (#260: no
        request for the item itself)."""
        def read():
            facts = item_facts(as_item(worker_gis()[1], rec))
            with dblock:
                con.execute("INSERT INTO LIFEBOAT_Copy VALUES (?, ?, ?, ?)", [rec["id"], rec.get("modified") or 0, datetime.datetime.now(), json.dumps(facts, default=str)])
            return facts
        return once(copies, (rec["id"], rec.get("modified") or 0), read)

    def lb_group(gid):
        """A Lifeboat group's members (None: no such group), read once ever."""
        if gid not in lb_group_obj:
            return None

        def read():
            try:
                m = T("group members", group_members, worker_gis()[1], gid)
            except Exception as e:
                m = err(e)
            with dblock:
                con.execute("INSERT INTO LIFEBOAT_Group VALUES (?, ?, ?)", [gid, datetime.datetime.now(), json.dumps(m)])
            return m
        return once(groups_read, gid, read)

    users = {}

    def lb_user(name):
        return once(users, name.lower(), lambda: T("owners", worker_gis()[1].users.get, name) is not None)

    looked_up = {}

    def lb_rec(iid):
        """The Lifeboat's record of an item: from the list, or, when the list was kept from an earlier run, looked up by
        id (a copy made since)."""
        if iid in lb_items or fresh:
            return lb_items.get(iid)

        def look():
            r = T("Lifeboat lists", _search_page, worker_gis()[1], f"id:{iid}", 1, 1).get("results", [])
            return r[0] if r else None
        return once(looked_up, iid, look)

    # ArcGIS Online answers kept in the database between runs (#260): whether an id is this organization's item (it
    # does not change), and each group's members (for AGOL_GROUP_MAX_AGE)
    con.execute("CREATE TABLE IF NOT EXISTS CHECK_OwnItem (item_id VARCHAR, ours BOOLEAN, read_at TIMESTAMP)")
    con.execute("CREATE TABLE IF NOT EXISTS CHECK_AgolGroup (group_id VARCHAR, read_at TIMESTAMP, facts VARCHAR)")
    own_items = {i: o for i, o in con.execute("SELECT item_id, ours FROM CHECK_OwnItem").fetchall()}
    group_since = datetime.datetime.now() - datetime.timedelta(seconds=AGOL_GROUP_MAX_AGE)
    agol_groups_kept = {g: json.loads(f) for g, f in con.execute(
        "SELECT group_id, facts FROM CHECK_AgolGroup WHERE read_at > ? QUALIFY ROW_NUMBER() OVER (PARTITION BY group_id ORDER BY read_at DESC) = 1",
        [group_since]).fetchall()}

    start = int(datetime.datetime(args.from_year, 1, 1, tzinfo=datetime.timezone.utc).timestamp() * 1000)
    end = int(datetime.datetime(args.to_year + 1, 1, 1, tzinfo=datetime.timezone.utc).timestamp() * 1000) - 1
    print(f"reading ArcGIS Online items created {args.from_year} to {args.to_year}" + (f" owned by {len(owners)} accounts" if owners else "") + " ...")
    query = f"orgid:{agol.properties.id}"
    if owners:
        query += " AND (" + " OR ".join('owner:"' + o.replace('"', "") + '"' for o in owners) + ")"
    agol_items = [x for x in (T("ArcGIS Online list", agol.content.get, i) for i in only_items) if x is not None] if only_items         else T("ArcGIS Online list", search_all, agol, query, start, end)
    if only_items and len(agol_items) < len(only_items):
        print(f"  not in ArcGIS Online: {', '.join(sorted(set(only_items) - {a.id for a in agol_items}))}")
    if owners:   # the search may match more loosely than an exact name: keep only these owners, in their order
        rank = {o.lower(): i for i, o in enumerate(owners)}
        agol_items = sorted((a for a in agol_items if (a.owner or "").lower() in rank), key=lambda a: (rank[a.owner.lower()], a.created or 0))
    print(f"  {len(agol_items)} items")

    org_id, url_key = agol.properties.id, (agol.properties.get("urlKey") or "").lower()

    def own_item(iid):
        """Is iid an item of this organization (not Esri's, and not some other 32-character code)? Asked once ever."""
        def read():
            agw = worker_gis()[0]
            try:
                r = T("references", agw._con.get, f"{agw._portal.resturl}content/items/{iid}")
            except Exception:
                return False   # not kept: asked again in a later run
            v = r.get("orgId") == org_id
            with dblock:
                con.execute("INSERT INTO CHECK_OwnItem VALUES (?, ?, ?)", [iid, v, datetime.datetime.now()])
            return v
        return once(own_items, iid, read)

    def agol_group(gid, g=None):
        """An ArcGIS Online group's title, owner, sharing and members (None: not found or not readable), from this run,
        the database (read within AGOL_GROUP_MAX_AGE) or one read."""
        def read():
            if gid in agol_groups_kept:
                return agol_groups_kept[gid]
            agw = worker_gis()[0]
            try:
                grp = g or T("group members", agw.groups.get, gid)
                if grp is None:
                    return None
                v = {"title": grp.title, "owner": grp.owner, "access": grp.access}
                try:
                    v["members"] = T("group members", group_members, agw, gid)
                except Exception:
                    v["members"] = None
            except Exception:
                return None
            with dblock:
                con.execute("INSERT INTO CHECK_AgolGroup VALUES (?, ?, ?)", [gid, datetime.datetime.now(), json.dumps(v)])
            return v
        return once(a_groups, gid, read)

    ours = {"item": own_item, "url": lambda u: org_id in u or (url_key and f"//{url_key}.maps.arcgis.com" in u.lower())}

    if db.exists(con, "LIFEBOAT_Check"):   # the item's type was first stored under "type", the name of a test
        con.execute("ALTER TABLE LIFEBOAT_Check ADD COLUMN IF NOT EXISTS item_type VARCHAR")   # and its owner under "owner"
        con.execute("ALTER TABLE LIFEBOAT_Check ADD COLUMN IF NOT EXISTS item_owner VARCHAR")
        con.execute("ALTER TABLE LIFEBOAT_Check ADD COLUMN IF NOT EXISTS access VARCHAR")      # version 6: sharing, for
        con.execute("ALTER TABLE LIFEBOAT_Check ADD COLUMN IF NOT EXISTS group_ids VARCHAR")   # the review page ("groups" is a test)
        con.execute("ALTER TABLE LIFEBOAT_Check ADD COLUMN IF NOT EXISTS lifeboat_owner VARCHAR")      # version 10: who holds
        con.execute("ALTER TABLE LIFEBOAT_Check ADD COLUMN IF NOT EXISTS owner_substituted BOOLEAN")   # the copy, if not its owner
        for c_ in ("agol_url", "lifeboat_url", "evidence", "evidence_sha256"):   # version 11: the audit trail (#236)
            con.execute(f"ALTER TABLE LIFEBOAT_Check ADD COLUMN IF NOT EXISTS {c_} VARCHAR")
    # the audit trail (kubernetes-config#236): what each check compared, on both sides, with both addresses
    agol_base, lb_base = agol.url.rstrip("/"), lb_gis.url.rstrip("/")
    item_url = lambda base, i: f"{base}/home/item.html?id={i}"
    group_url = lambda base, i: f"{base}/home/group.html?id={i}"
    user_url = lambda base, u: f"{base}/home/user.html?user={u}"
    accounts = {"agol": T("sign-in", lambda: agol.users.me.username), "lifeboat": T("sign-in", lambda: lb_gis.users.me.username)}
    code = code_version()

    def lb_group_id(gid):
        ag = a_groups.get(gid)
        return gid if lb_group(gid) is not None else (lb_by_key.get((ag["title"].lower(), ag["owner"].lower())) if ag else None)

    def group_evidence(gid, copy_groups=None):
        ag = a_groups.get(gid) or {}
        lid = lb_group_id(gid)
        lg, lo = (lb_group(lid) if lid else None), lb_group_obj.get(lid)
        members = ag.get("members") if isinstance(ag.get("members"), list) else None
        return {"agol_id": gid, "agol_url": group_url(agol_base, gid), "title": ag.get("title"), "owner": ag.get("owner"),
                "access": ag.get("access"), "members": len(members) if members is not None else None,
                "lifeboat_id": lid, "lifeboat_url": group_url(lb_base, lid) if lid else None,
                "lifeboat_title": lo.title if lo else None, "lifeboat_owner": lo.owner if lo else None,
                "lifeboat_members": len(lg) if isinstance(lg, list) else None,
                "members_not_in_lifeboat_group": sorted(set(members) - set(lg)) if members is not None and isinstance(lg, list) else None,
                **({"copy_shared_with_it": bool(lid and lid in copy_groups)} if copy_groups is not None else {})}

    def evidence(a, af, lb, lf, tests, detail, warns):
        e = {"checked_at": datetime.datetime.now().isoformat(timespec="seconds"), "check_version": CHECK_VERSION, "code": code,
             "layer_checks": "on" if LAYER_CHECKS else "OFF (--no-layer-checks)",
             "read_only_accounts": accounts, "tests": tests, "failures": detail, "warnings": warns,
             "agol": {"id": a.id, "url": item_url(agol_base, a.id), "title": a.title, "type": a.type, "owner": a.owner,
                      "created": str(ms_date(a.created)), "modified": str(ms_date(a.modified)), "size": af.get("size"),
                      "access": af.get("access")}}
        if lb:
            e["lifeboat"] = {"id": lb["id"], "url": item_url(lb_base, lb["id"]), "title": lb.get("title"), "type": lb.get("type"),
                             "owner": lb.get("owner"), "created": str(ms_date(lb.get("created"))), "modified": str(ms_date(lb.get("modified"))),
                             "size": (lf or {}).get("size"), "access": (lf or {}).get("access")}
            e["owner"] = {"agol": a.owner, "lifeboat": lb.get("owner"), "lifeboat_account_exists": lb_user(lb["owner"]),
                          "agol_owner_has_lifeboat_account": lb_user(a.owner), "lifeboat_profile_url": user_url(lb_base, lb["owner"]),
                          "substituted": "owner_substituted" in detail}
        e["groups"] = [group_evidence(gid, (lf or {}).get("groups", [])) for gid in af.get("groups", [])]
        al, ll = af.get("layers"), (lf or {}).get("layers")
        if isinstance(al, list):
            e["layers"] = []
            for i, (k, ax) in enumerate(al):
                lx = ll[i][1] if isinstance(ll, list) and i < len(ll) else {}
                e["layers"].append({"kind": k, "name": ax.get("name"), "geometry": [ax.get("geometry"), lx.get("geometry")],
                                    "spatial_reference": [ax.get("sr"), lx.get("sr")],
                                    "fields": [len(ax.get("fields", [])), len(lx.get("fields", [])) if lx else None],
                                    "features": [ax.get("features"), lx.get("features")],
                                    **({"attachments": [ax.get("attachments"), lx.get("attachments")]} if "attachments" in ax else {}),
                                    **({"first_features_match": same_sample(ax.get("sample"), lx.get("sample"))} if "sample" in ax else {})})
        if a.type in FILE_TYPES:
            e["files"] = {"agol_bytes": af.get("size"), "lifeboat_bytes": (lf or {}).get("size")}
        e["dependencies"] = [{"id": i, "this_organization": ours["item"](i), "in_lifeboat": i in lb_items,
                              "agol_url": item_url(agol_base, i), "lifeboat_url": item_url(lb_base, i) if i in lb_items else None}
                             for i in af.get("refs", [])]
        e["copy_points_at_agol"] = [u for u in (lf or {}).get("agol_urls", []) if ours["url"](u)]
        e["unchanged"] = {"agol_modified": str(ms_date(a.modified)), "copy_created": str(ms_date(lb.get("created"))) if lb else None}
        return e

    results = {}   # item id -> (owner, passed, substituted), this run's and carried forward, for the account checks
    previous = {}
    if db.exists(con, "LIFEBOAT_Check") and not args.recheck:   # only what the reuse needs (not each check's evidence)
        for r in con.execute("SELECT item_id, check_version, agol_modified, lifeboat_modified, passed, owner_substituted FROM LIFEBOAT_Check "
                             "QUALIFY ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY checked_at DESC) = 1").df().to_dict("records"):
            previous[r["item_id"]] = r
    a_groups, checked, reused, passed = {}, 0, 0, 0
    types = {**{k: "BOOLEAN" for k in TESTS + ["passed"]}, "agol_modified": "BIGINT", "lifeboat_modified": "BIGINT",
             "check_version": "INTEGER", "backup_year": "INTEGER", "seconds": "DOUBLE", "owner_substituted": "BOOLEAN",
             "created": "TIMESTAMP", "modified": "TIMESTAMP", "lifeboat_created": "TIMESTAMP", "checked_at": "TIMESTAMP",   # a first row with none must not fix the type
             **{c_: "VARCHAR" for c_ in ("agol_url", "lifeboat_url", "evidence", "evidence_sha256", "lifeboat_owner")}}

    def check_one(a):
        """One item, in a worker: ("reused", previous row) or ("checked", row, passed)."""
        lb = lb_rec(a.id)
        basis = {"agol_modified": a.modified or 0, "lifeboat_modified": (lb.get("modified") or 0) if lb else 0, "check_version": CHECK_VERSION}
        p = previous.get(a.id)
        same_version = p and p["check_version"] == CHECK_VERSION   # 11: every item checked again, for its evidence
        if p and same_version and all(p[k] == v for k, v in basis.items() if k != "check_version"):
            return "reused", p, None
        t0 = time.perf_counter()
        running[a.id] = (a, lb, basis, t0)
        try:
            return check_fresh(a, lb, basis, t0)
        finally:
            running.pop(a.id, None)

    def stalled_row(a, lb, basis, t0):
        """The row for an item still being checked when the run stalled: failed, "did not finish", so the restarted sweep
        reuses it (skips it) until the item or its copy changes, instead of hanging on it again (8 December 2026: the sweep
        hung twice on the same batch, owners 451-475)."""
        tests = {k: None for k in TESTS}
        detail = {"error": f"the check did not finish in {STALL_SECONDS // 60} minutes (the run stalled on it); skipped until the item changes"}
        ev_text, ev_sha = sealed({"checked_at": datetime.datetime.now().isoformat(timespec="seconds"), "check_version": CHECK_VERSION,
                                  "code": code, "tests": tests, "failures": detail})
        return {"run_id": run_id, "checked_at": datetime.datetime.now(), "item_id": a.id, "title": a.title, "item_type": a.type,
                "item_owner": a.owner, "created": ms_date(a.created), "modified": ms_date(a.modified), "backup_year": ms_date(a.created).year,
                "lifeboat_item_id": lb["id"] if lb else "", "lifeboat_created": ms_date(lb.get("created")) if lb else None,
                "access": None, "group_ids": "[]", **basis, "lifeboat_owner": lb.get("owner") if lb else None, "owner_substituted": False,
                **tests, "passed": False, "failed_tests": "did not finish", "warnings": "", "detail": json.dumps(detail),
                "seconds": round(time.perf_counter() - t0, 2), "agol_url": item_url(agol_base, a.id),
                "lifeboat_url": item_url(lb_base, lb["id"]) if lb else None, "evidence": ev_text, "evidence_sha256": ev_sha}

    def check_fresh(a, lb, basis, t0):
        af = {"access": None, "groups": []}
        _budget.deadline, _budget.hit = time.perf_counter() + ITEM_BUDGET_SECONDS, False
        try:
            if lb is None:
                # No copy in the Lifeboat: the only result is "not found", so nothing more is read (#277: a quarter of all
                # items, read in full before). The facts come from the search record.
                rec = getattr(a, "_rec", None) or {}
                af = {"type": a.type, "owner": a.owner, "size": rec.get("size"), "created": a.created, "modified": a.modified,
                      "keywords": rec.get("typeKeywords") or [], "protected": bool(rec.get("protected")),
                      "content_status": rec.get("contentStatus") or "",
                      "access": {"shared": "private"}.get(rec.get("access") or "private", rec.get("access") or "private"),
                      "groups": [], "refs": [], "agol_urls": [], "not_read": "no copy in the Lifeboat"}
                tests, detail, warns = compare(af, None, a_groups, lb_group, lb_by_key, lb_items, lb_user, ours)
                return finish(a, lb, basis, t0, af, None, tests, detail, warns)
            agw = worker_gis()[0]
            rec = getattr(a, "_rec", None)
            af = item_facts(as_item(agw, rec) if rec else agw.content.get(a.id))   # on this worker's own connection
            for gid in af["groups"]:
                agol_group(gid)
            lf = lb_copy(lb) if lb else None
            tests, detail, warns = compare(af, lf, a_groups, lb_group, lb_by_key, lb_items, lb_user, ours)
        except Exception as e:
            tests, detail, warns, lf = {k: None for k in TESTS}, {"error": str(e)[:500]}, [], None
        finally:
            _budget.deadline = None
        if _budget.hit:
            detail["error"] = f"too slow to check: over the {ITEM_BUDGET_SECONDS} s an item may take (the rest was not read)"
        return finish(a, lb, basis, t0, af, lf, tests, detail, warns)

    def finish(a, lb, basis, t0, af, lf, tests, detail, warns):
        applicable = [v for v in tests.values() if v is not None]
        ok = bool(applicable) and all(applicable) and "error" not in detail
        try:
            ev = evidence(a, af, lb, lf if lb else None, tests, detail, warns)
        except Exception as e:
            ev = {"checked_at": datetime.datetime.now().isoformat(timespec="seconds"), "check_version": CHECK_VERSION, "code": code,
                  "tests": tests, "failures": detail, "evidence_error": str(e)[:500]}
        ev_text, ev_sha = sealed(ev)
        row = {"run_id": run_id, "checked_at": datetime.datetime.now(), "item_id": a.id, "title": a.title, "item_type": a.type,
               "item_owner": a.owner, "created": ms_date(a.created), "modified": ms_date(a.modified), "backup_year": ms_date(a.created).year,
               "lifeboat_item_id": lb["id"] if lb else "", "lifeboat_created": ms_date(lb.get("created")) if lb else None,
               "access": af["access"], "group_ids": json.dumps(af["groups"]), **basis,
               "lifeboat_owner": lb.get("owner") if lb else None, "owner_substituted": "owner_substituted" in detail, **tests, "passed": ok, "failed_tests": ", ".join(k for k, v in tests.items() if v is False) or ("too slow" if "too slow" in str(detail.get("error", "")) else ""),
               "warnings": "; ".join(warns), "detail": json.dumps(detail, default=str), "seconds": round(time.perf_counter() - t0, 2),
               "agol_url": item_url(agol_base, a.id), "lifeboat_url": item_url(lb_base, lb["id"]) if lb else None,
               "evidence": ev_text, "evidence_sha256": ev_sha}
        return "checked", row, ok

    running = {}   # item id -> (item, its Lifeboat record, basis, start): the checks under way, for a stall
    print(f"  checking with {args.workers} workers")
    futures = [pool(args.workers).submit(check_one, a) for a in agol_items]
    here = {"state": "checking", "batch": args.batch, "queue_size": args.queue_size, "items": len(agol_items)}
    beat(force=True, done=0, running=[], quiet_seconds=0, **here)
    try:
        pending, n, last_done = set(futures), 0, time.time()

        def under_way():
            now_ = time.perf_counter()
            return sorted(({"id": x[0].id, "type": x[0].type, "title": (x[0].title or "")[:80], "owner": x[0].owner,
                            "seconds": round(now_ - x[3])} for x in list(running.values())), key=lambda r: -r["seconds"])
        while pending:
            done, pending = wait(pending, timeout=HEARTBEAT_SECONDS, return_when=FIRST_COMPLETED)
            if done:
                last_done = time.time()
            beat(done=n, running=under_way(), quiet_seconds=round(time.time() - last_done), **here)
            if not done and time.time() - last_done < STALL_SECONDS:
                continue
            if not done:
                import faulthandler
                print(f"  STALLED: no item finished in {STALL_SECONDS // 60} minutes ({n} of {len(agol_items)} done). "
                      "Every thread's stack follows; exiting so the sweep restarts.", flush=True)
                faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
                sys.stderr.flush()
                stuck = list(running.values())
                try:   # record what it was stuck on, so the restart skips those items instead of hanging on them again
                    if stuck and dblock.acquire(timeout=60):
                        frame = pd.DataFrame([stalled_row(*x) for x in stuck])
                        for k in TESTS + ["passed"]:
                            frame[k] = frame[k].astype("object")
                        db.write(con, "LIFEBOAT_Check", frame, mode="append", types=types)
                        # the run's own record too, so its time is not lost (Dan, 8 December 2026: "keep track of how
                        # long everything takes to run for the paper")
                        runs_columns(con)
                        db.write(con, "LIFEBOAT_Runs", pd.DataFrame([{
                            "run_id": run_id, "at": now, "from_year": args.from_year, "to_year": args.to_year, "batch": args.batch,
                            "queue_size": args.queue_size, "items": len(agol_items), "passed": None, "checked": n,
                            "carried_forward": None, "check_version": CHECK_VERSION, "seconds": round(time.perf_counter() - started, 1),
                            "timing": json.dumps({k: round(v, 1) for k, v in T.s.most_common()}),
                            **run_facts(args, f"stalled after {n} of {len(agol_items)}")}]), mode="append", types=RUNS_TYPES)
                        con.close()
                    print(f"  recorded as not finished, skipped until they change: {', '.join(x[0].id + ' (' + str(x[0].type) + ')' for x in stuck)}", flush=True)
                except Exception as e:
                    print(f"  could not record the stuck items: {e}", flush=True)
                os._exit(75)
            for fut in done:
                n += 1
                kind, row, ok = fut.result()
                if kind == "reused":
                    reused += 1
                    passed += bool(row["passed"])
                    results[row["item_id"]] = (None, bool(row["passed"]), bool(row.get("owner_substituted")))
                else:
                    frame = pd.DataFrame([row])
                    for k in TESTS + ["passed"]:
                        frame[k] = frame[k].astype("object")
                    with dblock:
                        db.write(con, "LIFEBOAT_Check", frame, mode="append", types=types)   # saved as it goes
                    results[row["item_id"]] = (row["item_owner"], ok, bool(row["owner_substituted"]))
                    checked += 1
                    passed += ok
                if n % 10 == 0:
                    print(f"  {n} of {len(agol_items)} ({checked} checked, {reused} unchanged)", flush=True)
    except BaseException:
        for f_ in futures:
            f_.cancel()
        raise
    owner_of = {a.id: a.owner for a in agol_items}   # the owner as listed now (a reused row's owner may be older)
    results = {i: (owner_of.get(i), r[1], r[2]) for i, r in results.items()}

    # each owner's account (with --owners): its Lifeboat account, its items here, and the groups it owns
    account_rows = []
    for o in owners:
        try:
            owned = T("groups owned", agol.groups.search, query=f'owner:"{o}"', max_groups=1000)
        except Exception as e:
            owned = err(e)
        for g in owned if isinstance(owned, list) else []:
            if agol_group(g.id, g) is None:
                a_groups[g.id] = {"title": g.title, "owner": g.owner, "access": g.access, "members": None}
        mine = [(i, r) for i, r in results.items() if (r[0] or "").lower() == o.lower()]
        groups = [group_evidence(g.id) for g in owned] if isinstance(owned, list) else []
        exists = lb_user(o)
        ev = {"verified_at": datetime.datetime.now().isoformat(timespec="seconds"), "check_version": CHECK_VERSION, "code": code,
              "read_only_accounts": accounts, "account": o, "agol_profile_url": user_url(agol_base, o),
              "lifeboat_account_exists": exists, "lifeboat_profile_url": user_url(lb_base, o) if exists else None,
              "years": [args.from_year, args.to_year],
              "items": [{"id": i, "passed": r[1], "owner_substituted": r[2], "agol_url": item_url(agol_base, i)} for i, r in mine],
              "groups_owned": groups if isinstance(owned, list) else owned}
        items_ok = sum(1 for _, r in mine if r[1])
        groups_ok = sum(1 for g in groups if g["lifeboat_id"])
        complete = isinstance(owned, list) and items_ok == len(mine) and groups_ok == len(groups) and (exists or not groups)
        text, sha = sealed(ev)
        account_rows.append({"run_id": run_id, "verified_at": datetime.datetime.now(), "account": o, "agol_profile_url": user_url(agol_base, o),
                             "lifeboat_account_exists": exists, "lifeboat_profile_url": user_url(lb_base, o) if exists else None,
                             "items": len(mine), "items_confirmed": items_ok, "items_substituted": sum(1 for _, r in mine if r[2]),
                             "groups_owned": len(groups), "groups_in_lifeboat": groups_ok, "complete": complete,
                             "evidence": text, "evidence_sha256": sha})
    if account_rows:
        db.write(con, "LIFEBOAT_AccountCheck", pd.DataFrame(account_rows), mode="append",
                 types={"lifeboat_profile_url": "VARCHAR", "lifeboat_account_exists": "BOOLEAN", "complete": "BOOLEAN", "items": "INTEGER",
                        "items_confirmed": "INTEGER", "items_substituted": "INTEGER", "groups_owned": "INTEGER", "groups_in_lifeboat": "INTEGER"})

    if a_groups:
        group_rows = []
        for gid in a_groups:
            ge = group_evidence(gid)
            ev = {"verified_at": datetime.datetime.now().isoformat(timespec="seconds"), "check_version": CHECK_VERSION, "code": code,
                  "read_only_accounts": accounts, **ge}
            text, sha = sealed(ev)
            group_rows.append({"run_id": run_id, "verified_at": datetime.datetime.now(), "group_id": gid, "title": ge["title"], "owner": ge["owner"],
                               "members": ge["members"], "lifeboat_group_id": ge["lifeboat_id"], "lifeboat_url": ge["lifeboat_url"],
                               "lifeboat_owner": ge["lifeboat_owner"], "lifeboat_members": ge["lifeboat_members"],
                               "members_missing": len(ge["members_not_in_lifeboat_group"]) if ge["members_not_in_lifeboat_group"] is not None else None,
                               "in_lifeboat": ge["lifeboat_id"] is not None, "evidence": text, "evidence_sha256": sha})
        db.write(con, "LIFEBOAT_GroupCheck", pd.DataFrame(group_rows), mode="append",
                 types={"members": "INTEGER", "lifeboat_members": "INTEGER", "members_missing": "INTEGER", "title": "VARCHAR", "owner": "VARCHAR",
                        "lifeboat_group_id": "VARCHAR", "lifeboat_url": "VARCHAR", "lifeboat_owner": "VARCHAR", "in_lifeboat": "BOOLEAN"})
        db.write(con, "AGOL_Group", pd.DataFrame([{"run_id": run_id, "read_at": now, "group_id": gid, "found": g is not None,
                                                   "title": (g or {}).get("title"), "owner": (g or {}).get("owner"), "access": (g or {}).get("access"),
                                                   "members": json.dumps((g or {}).get("members"))} for gid, g in a_groups.items()]), mode="append")
    total = time.perf_counter() - started
    timing = {k: round(v, 1) for k, v in T.s.most_common()}
    runs_columns(con)
    db.write(con, "LIFEBOAT_Runs", pd.DataFrame([{"run_id": run_id, "at": now, "from_year": args.from_year, "to_year": args.to_year,
                                                  "batch": args.batch, "queue_size": args.queue_size,
                                                  "items": len(agol_items), "passed": passed, "checked": checked, "carried_forward": reused,
                                                  "check_version": CHECK_VERSION, "seconds": round(total, 1), "timing": json.dumps(timing),
                                                  **run_facts(args, "finished")}]), mode="append", types=RUNS_TYPES)
    latest = con.execute(f"SELECT item_id, backup_year, {', '.join(db.q(k) for k in TESTS)} FROM LIFEBOAT_Check "
                         "QUALIFY ROW_NUMBER() OVER (PARTITION BY item_id ORDER BY checked_at DESC) = 1").df()
    latest = latest[latest["backup_year"].between(args.from_year, args.to_year)]
    con.close()
    print(f"run {run_id}: {len(agol_items)} items, {passed} passed; {checked} checked, {reused} unchanged, in {total / 60:.1f} min")
    print("time by step (s):", timing)
    # failures among this run's items only (it counted every item ever checked in the database, so a run in which
    # everything passed still printed "failing" lines; 7 December 2026)
    mine = latest[latest["item_id"].isin({getattr(i, "id", i) for i in agol_items})]
    for k in TESTS:
        n_ = int((mine[k] == False).sum())  # noqa: E712
        if n_:
            print(f"  this run's items failing {k}: {n_}")
    return run_id, checked, len(agol_items)


if __name__ == "__main__":
    main()
