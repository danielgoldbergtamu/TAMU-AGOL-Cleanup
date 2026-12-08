"""Does an item work now? A before picture for a delete, and the comparison after a restore (kubernetes-config#258).

Why (the maintainer, 7 December 2026, after the first restore test): "I probably should have tested that the map
displayed before we deleted it so I could know what it was supposed to look like after a restore." The restored web map
was identical to its Lifeboat copy, but its main layer did not load: it drew from an Esri service retired years ago.
Nothing had recorded that before the delete.

What is checked, one request each, read-only:
  - a web map: every operational layer, table and basemap layer (by its address, or by the item it names);
  - a layer or service item (feature, map, image, vector tile, scene): its own service;
  - an app, dashboard, story or survey: every item it names (a web map's layers in turn) by item id;
  - any other item (a file): that its data can be downloaded.

Each layer is recorded with whether it answered, what it said and whether it is this organization's. The dry run
records the picture in DELETE_Works with the set; the restore checks the restored copy the same way and compares
layer by layer (by position and title: a restored hosted layer has a new address).
"""
import datetime
import json
import re
import urllib.parse

import requests

TIMEOUT = 20
SERVICE_TYPES = ("Feature Service", "Map Service", "Image Service", "Vector Tile Service", "Scene Service", "WMS", "WMTS",
                 "Feature Collection")
ID_RE = re.compile(r"\b[0-9a-f]{32}\b")
WORKS_SCHEMA = """CREATE TABLE IF NOT EXISTS DELETE_Works (set_id VARCHAR, run_id VARCHAR, phase VARCHAR, item_id VARCHAR,
    checked_item_id VARCHAR, checked_at TIMESTAMP, works BOOLEAN, summary VARCHAR, detail VARCHAR)"""


def _answers(gis, url):
    """(answered, what it said) for one service address: ?f=json, with the sign-in for ArcGIS hosted services."""
    try:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        if host.endswith("arcgis.com"):
            r = gis._con.get(url, {"f": "json"})
            if isinstance(r, dict) and r.get("error"):
                return False, f"error {r['error'].get('code')}: {r['error'].get('message')}"
            return True, "answered"
        resp = requests.get(url, params={"f": "json"}, timeout=TIMEOUT)
        if resp.status_code != 200:
            return False, f"HTTP {resp.status_code}"
        try:
            body = resp.json()
        except ValueError:
            return True, "answered (not JSON)"
        if isinstance(body, dict) and body.get("error"):
            return False, f"error {body['error'].get('code')}: {body['error'].get('message')}"
        return True, "answered"
    except Exception as e:   # no such host, refused, timed out
        return False, f"{type(e).__name__}: {str(e)[:160]}"


def _layers_of_map(data):
    """[(title, address or None, item id or None)] for every layer and table a web map draws."""
    out = []

    def walk(layers, kind):
        for L in layers or []:
            if L.get("layers") and not L.get("url"):   # a group layer
                walk(L["layers"], kind)
                continue
            out.append((f"{kind}: {L.get('title') or L.get('id') or '?'}", L.get("url"), L.get("itemId")))
    walk(data.get("operationalLayers"), "layer")
    walk(data.get("tables"), "table")
    walk((data.get("baseMap") or {}).get("baseMapLayers"), "basemap")
    return out


def check(gis, item, depth=0):
    """{"works", "summary", "layers": [{"what", "url", "host", "ok", "detail", "ours"}]} for an item, now."""
    org_id = gis.properties.id
    layers = []

    def add(what, url, item_id=None):
        ours = None
        if not url and not item_id:   # features stored in the map itself (a feature collection, map notes)
            layers.append({"what": what, "url": None, "host": None, "ok": True, "ours": True, "detail": "stored in the item itself"})
            return
        if not url and item_id:
            ref = gis.content.get(item_id)
            if ref is None:
                layers.append({"what": what, "url": None, "host": None, "ok": False, "ours": None,
                               "detail": f"the item it names, {item_id}, does not exist or cannot be read"})
                return
            url, ours = ref.url, getattr(ref, "orgId", None) == org_id
            if not url:   # an item with no address of its own (a file, a map): it exists, which is all a layer needs
                layers.append({"what": what, "url": None, "host": None, "ok": True, "ours": ours, "detail": f"item {item_id} exists"})
                return
        ok, detail = _answers(gis, url)
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        layers.append({"what": what, "url": url, "host": host, "ok": ok, "detail": detail,
                       "ours": ours if ours is not None else (org_id.lower() in url.lower())})

    typ = item.type or ""
    if typ == "Web Map":
        for what, url, iid in _layers_of_map(item.get_data() or {}):
            add(what, url, iid)
    elif typ in SERVICE_TYPES and item.url:
        add(f"its service ({typ})", item.url)
    elif typ in ("Web Mapping Application", "Dashboard", "StoryMap", "Web Experience", "Form", "Hub Site Application",
                 "Hub Page", "Site Application", "Site Page", "Application", "Story Map") or (item.get_data() if typ.endswith("Application") else None):
        try:
            text = json.dumps(item.get_data() or {})
        except Exception:
            text = ""
        for iid in dict.fromkeys(ID_RE.findall(text)):
            if iid == item.id:
                continue
            ref = gis.content.get(iid)
            if ref is None:
                continue   # a 32-character code that is not an item (app settings use them too)
            if ref.type == "Web Map" and depth == 0:
                sub = check(gis, ref, depth=1)
                for L in sub["layers"]:
                    layers.append({**L, "what": f"{ref.title}: {L['what']}"})
            else:
                add(f"uses {ref.type}: {ref.title}", ref.url, None if ref.url else iid)
    else:   # a file or anything else: its data downloads
        try:
            r = gis._con._session.get(f"{gis._portal.resturl}content/items/{item.id}/data", stream=True, timeout=TIMEOUT)
            ok, detail = r.status_code == 200, f"download HTTP {r.status_code}"
            r.close()
        except Exception as e:
            ok, detail = False, f"{type(e).__name__}: {str(e)[:160]}"
        layers.append({"what": f"its file ({typ})", "url": None, "host": None, "ok": ok, "detail": detail, "ours": True})
    return {"works": all(L["ok"] for L in layers), "summary": summary(layers), "layers": layers}


def summary(layers):
    if not layers:
        return "works now: it uses no layers"
    bad = [L for L in layers if not L["ok"]]
    if not bad:
        return f"works now: all {len(layers)} answer" if len(layers) > 1 else f"works now: {layers[0]['what']} answers"
    own_bad = [L for L in bad if L.get("ours")]
    hosts = sorted({L.get("host") or L["what"] for L in bad})
    text = f"{len(bad)} of {len(layers)} do not answer now ({', '.join(hosts)})"
    return ("ITS OWN DATA DOES NOT ANSWER; " if own_bad else "works now, except: ") + text


def compare(before, after):
    """(as good as before, text): the restored copy against the picture taken before the delete. Layers are matched
    by position and title, since a restored hosted layer has a new address."""
    if before is None:
        return None, "no picture from before the delete (dry run made before kubernetes-config#258)"
    worse, same_bad = [], []
    for i, a in enumerate(after["layers"]):
        b = before["layers"][i] if i < len(before["layers"]) else None
        if a["ok"]:
            continue
        if b is not None and not b["ok"]:
            same_bad.append(f"{a['what']} ({b.get('host') or b['detail']})")
        else:
            worse.append(f"{a['what']}: {a['detail']}")
    if len(after["layers"]) != len(before["layers"]):
        worse.append(f"{len(after['layers'])} layers now, {len(before['layers'])} before the delete")
    if worse:
        return False, "WORSE THAN BEFORE THE DELETE: " + "; ".join(worse)
    if same_bad:
        return True, "works as before the delete; did not answer before it either: " + "; ".join(same_bad)
    return True, "works as before the delete: " + after["summary"].replace("works now: ", "")


def record(con, set_id, run_id, phase, item_id, checked_item_id, result):
    con.execute(WORKS_SCHEMA)
    con.execute("INSERT INTO DELETE_Works VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [set_id, run_id, phase, item_id, checked_item_id, datetime.datetime.now(), result["works"], result["summary"],
                 json.dumps(result["layers"])])


def before_picture(con, set_id, item_id):
    """The newest picture the dry runs of this set took of the item, or None."""
    if not con.execute("SELECT 1 FROM information_schema.tables WHERE table_name = 'DELETE_Works'").fetchone():
        return None
    r = con.execute("SELECT works, summary, detail FROM DELETE_Works WHERE set_id = ? AND item_id = ? AND phase = 'dry-run' "
                    "ORDER BY checked_at DESC LIMIT 1", [set_id, item_id]).fetchone()
    return {"works": r[0], "summary": r[1], "layers": json.loads(r[2])} if r else None
