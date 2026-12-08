"""Tests of the org-wide item dependencies (tools/item_dependencies.py) and the delete gate reading it (kubernetes-config#279).
Made-up ids and example.com addresses; nothing signs in. Run: python tests/test_item_dependencies.py"""
import os
import sys
import tempfile

import duckdb

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, "tools"))

A, B, C, M = "a" * 32, "b" * 32, "c" * 32, "d" * 32


def main():
    import item_dependencies as dm

    # addresses: case, http, trailing slash and layer number do not matter
    svc = "https://services.example.com/x/arcgis/rest/services/Roads/FeatureServer"   # leak-check: allow
    assert dm.norm_url(svc.upper().replace("HTTPS", "http") + "/3/") == dm.norm_url(svc)
    catalog, by_url = {A, B, C}, {dm.norm_url(svc): C}
    text = f'{{"layers": [{{"itemId": "{A}"}}, {{"url": "{svc}/0"}}], "self": "{M}", "other": "{"e" * 32}"}}'
    links = dm.links_of(text, M, catalog, by_url)
    assert links == [(A, "id"), (C, "address")], links   # not itself, not an id outside the catalog
    # an address whose item is already named by id is not counted twice
    assert dm.links_of(f'"{C}" "{svc}"', M, catalog, by_url) == [(C, "id")]

    # a hand run has no time cap; it only stops starting new items at 06:15 Chicago time, for the 06:30 daily run
    import datetime
    from zoneinfo import ZoneInfo
    tz = ZoneInfo("America/Chicago")
    t = datetime.datetime(2026, 12, 8, 9, 0, tzinfo=tz).timestamp()
    assert dm.stop_time(t) == (float("inf"), "")
    at, why = dm.stop_time(t, 0, "06:15")
    assert datetime.datetime.fromtimestamp(at, tz) == datetime.datetime(2026, 12, 9, 6, 15, tzinfo=tz) and "06:15" in why
    assert dm.stop_time(t, 60, "06:15")[1] == "time cap"   # whichever comes first
    t = datetime.datetime(2026, 12, 9, 5, 0, tzinfo=tz).timestamp()
    assert datetime.datetime.fromtimestamp(dm.stop_time(t, 0, "06:15")[0], tz).hour == 6

    # the delete gate: a current owner's web map that uses a layer only by its address is seen through the item dependencies
    tmp = tempfile.mkdtemp()
    serve = os.path.join(tmp, "serve.duckdb")
    con = duckdb.connect(serve)
    con.execute("CREATE TABLE DASH_Account (key VARCHAR, user VARCHAR, email VARCHAR, classification VARCHAR, status VARCHAR, "
                "supervisor VARCHAR, protected VARCHAR, last_login VARCHAR, joined VARCHAR)")
    con.execute("INSERT INTO DASH_Account VALUES ('cur', 'cur', 'cur@example.com', 'current', 'kept', '', '', '2026-12-01', '2020-01-01'),"
                "('gone', 'gone', 'gone@example.com', 'not in Entra', 'flagged', '', '', '2018-01-01', '2015-01-01')")   # leak-check: allow
    con.execute("CREATE TABLE DASH_Item (item_id VARCHAR, owner VARCHAR)")
    con.execute(f"INSERT INTO DASH_Item VALUES ('{M}', 'cur'), ('{C}', 'gone')")
    con.execute("CREATE TABLE AGOL_ItemDeps (item_id VARCHAR, depends_on VARCHAR, via VARCHAR, read_at TIMESTAMP)")
    con.execute(f"INSERT INTO AGOL_ItemDeps VALUES ('{M}', '{C}', 'address', now())")
    con.close()
    from tools import delete_live
    facts = delete_live.Facts(serve)
    assert facts.used_by.get(C) == [M], facts.used_by
    why = delete_live.current_dependents([C], {}, facts)
    assert why and M in why[0], why
    print("item dependencies: all tests passed")


if __name__ == "__main__":
    main()
