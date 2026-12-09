"""tools/credits.py (kubernetes-config#312): the usage pieces a run takes, storing and replacing days, parsing a credit
report, and taking reports once (again when changed). Made-up accounts only."""
import datetime
import os
import sys

import duckdb

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
import credits  # noqa: E402

D = datetime.date
REPORT = """Organization: Example University
StartTime:    1793491200
EndTime:      1796083199
Credits Consumed by,App Title,Geocoding,Feature Storage,Spatial Analysis
user_a,Map Viewer,0.0,0.0,3.13
Example University,,0.0,252654.1,0.0
user_b,,0.0,0.0,0.0
user_c,ArcGIS Pro,43.2,0.0,0.5
"""


def ms(d):
    return str(credits.day_ms(d))


def test_chunks():
    today = D(2026, 12, 9)
    # nothing taken: the newest 4 days first, then from the oldest the API answers, 7 days at a time
    c = credits.chunks_to_take(set(), today, max_back=20)
    assert c[0] == (D(2026, 12, 5), D(2026, 12, 8)), c[0]
    assert c[1] == (D(2026, 11, 19), D(2026, 11, 25)), c[1]
    assert c[-1] == (D(2026, 12, 3), D(2026, 12, 4)), c[-1]
    days = sum((b - a).days + 1 for a, b in c)
    assert days == 20, days
    # all taken but a gap: the refresh, then only the gap
    taken = {today - datetime.timedelta(days=i) for i in range(1, 21)} - {D(2026, 11, 28), D(2026, 11, 29)}
    assert credits.chunks_to_take(taken, today, max_back=20)[1:] == [(D(2026, 11, 28), D(2026, 11, 29))]


def test_usage_store_and_replace():
    con = duckdb.connect()
    credits.ensure(con)
    answers = {"stype": {"data": [{"stype": "features", "credits": [[ms(D(2026, 11, 2)), "12545.5"], [ms(D(2026, 11, 3)), "0.0"]]},
                                  {"username": "user_a", "stype": "geocode", "credits": [[ms(D(2026, 11, 3)), "4.0"]]}]},
               "etype": {"data": [{"etype": "stg", "credits": [[ms(D(2026, 11, 2)), "12545.5"]]}]}}
    # one piece, 2-3 November, then 3 November again with a new figure: replaced, not added
    s =credits.usage_rows(answers["stype"], "stype")
    e = credits.usage_rows(answers["etype"], "etype")
    assert s == [(D(2026, 11, 2), "", "features", 12545.5), (D(2026, 11, 3), "user_a", "geocode", 4.0)], s
    credits.store_usage(con, D(2026, 11, 2), D(2026, 11, 3), s, e)
    credits.store_usage(con, D(2026, 11, 3), D(2026, 11, 3), [(D(2026, 11, 3), "user_a", "geocode", 5.0)], [])
    rows = con.execute("SELECT day, username, stype, credits FROM CREDITS_Usage ORDER BY day").fetchall()
    assert rows == [(D(2026, 11, 2), "", "features", 12545.5), (D(2026, 11, 3), "user_a", "geocode", 5.0)], rows
    assert con.execute("SELECT COUNT(*) FROM CREDITS_UsageDays").fetchone()[0] == 2
    assert con.execute("SELECT COUNT(*) FROM CREDITS_UsageKind").fetchone()[0] == 1


def test_take_usage_runs_every_piece():
    con = duckdb.connect()
    credits.ensure(con)
    seen = []

    def get(p):
        seen.append((p["startTime"], p["groupby"]))
        return {"data": []}
    credits.take_usage(con, get, D(2026, 12, 9), 0, log=lambda *_: None)
    days = con.execute("SELECT COUNT(DISTINCT day) FROM CREDITS_UsageDays").fetchone()[0]
    assert days == credits.KEEP_DAYS, days
    assert all(g in ("username,stype", "username,etype") for _, g in seen)
    # a second run takes only the newest days again
    seen.clear()
    credits.take_usage(con, get, D(2026, 12, 9), 0, log=lambda *_: None)
    assert len(seen) == 2, len(seen)


def test_report():
    start, end, rows, _ = credits.parse_report(REPORT)
    assert (start, end) == (datetime.datetime(2026, 11, 1), datetime.datetime(2026, 11, 30, 23, 59, 59)), (start, end)
    assert ("Example University", "", "Feature Storage", 252654.1) in rows
    assert ("user_c", "ArcGIS Pro", "Geocoding", 43.2) in rows
    assert not any(r[0] == "user_b" for r in rows)
    assert len(rows) == 4, rows

    con = duckdb.connect()
    credits.ensure(con)
    item = {"id": "a" * 32, "title": "OrganizationCreditsMonth_11/2026", "modified": 1, "description": "Generated at 2026-12-09T15:25:28Z.",
            "typeKeywords": ["Administrative Report", "ReportKey ACCOUNT CREDITS MONTHLY (2026-11)"]}
    other = {"id": "b" * 32, "title": "OrganizationItems", "modified": 1, "typeKeywords": ["ReportKey ACCOUNT CONTENT (2026-12-09)"]}
    fetched = []
    fetch = lambda it: fetched.append(it["id"]) or REPORT  # noqa: E731
    assert credits.take_reports(con, [item, other], fetch, log=lambda *_: None) == 1
    assert credits.take_reports(con, [item], fetch, log=lambda *_: None) == 0          # the same: not again
    assert credits.take_reports(con, [{**item, "modified": 2}], fetch, log=lambda *_: None) == 1   # changed: replaced
    assert fetched == ["a" * 32, "a" * 32]
    r = con.execute("SELECT kind, generated, \"rows\" FROM CREDITS_Report").fetchall()
    assert r == [("monthly", "2026-12-09T15:25:28Z", 4)], r
    assert con.execute("SELECT COUNT(*) FROM CREDITS_ReportUsage").fetchone()[0] == 4


def test_balance():
    con = duckdb.connect()
    credits.ensure(con)
    assert credits.take_balance(con, {"subscriptionInfo": {"availableCredits": 299611.97, "type": "Education Site License",
                                                           "state": "active", "expDate": 1822373999000}}) == 299611.97
    r = con.execute("SELECT available_credits, license_type, license_expires FROM CREDITS_Balance").fetchone()
    assert r[0] == 299611.97 and r[1] == "Education Site License" and r[2].year == 2027, r


def test_errors():
    """A rate limit is never recorded as an empty day; only "Error generating usage report" at the oldest end is."""
    import time as _t
    con = duckdb.connect()
    credits.ensure(con)
    sleep, _t.sleep = _t.sleep, lambda s: None
    try:
        def busy(p):
            raise RuntimeError("Too many requests. Please try again later. (Error Code: 400)")
        try:
            credits.take_usage(con, busy, D(2026, 12, 9), 0, log=lambda *_: None)
            raise AssertionError("a rate limit must stop the run")
        except RuntimeError as e:
            assert "Too many" in str(e)
        assert con.execute("SELECT COUNT(*) FROM CREDITS_UsageDays").fetchone()[0] == 0

        def old_end(p):
            if p["startTime"] < credits.day_ms(D(2024, 12, 20)):
                raise RuntimeError("Error generating usage report. (Error Code: 400)")
            return {"data": []}
        credits.take_usage(con, old_end, D(2026, 12, 9), 0, log=lambda *_: None)
        assert con.execute("SELECT COUNT(DISTINCT day) FROM CREDITS_UsageDays").fetchone()[0] == credits.KEEP_DAYS

        def mid_error(p):
            raise RuntimeError("Error generating usage report. (Error Code: 400)")
        con2 = duckdb.connect()
        credits.ensure(con2)
        try:
            credits.take_usage(con2, mid_error, D(2026, 12, 9), 0, log=lambda *_: None)
            raise AssertionError("the newest days failing must stop the run")
        except RuntimeError:
            pass
    finally:
        _t.sleep = sleep


if __name__ == "__main__":
    test_chunks()
    test_usage_store_and_replace()
    test_take_usage_runs_every_piece()
    test_report()
    test_balance()
    test_errors()
    print("credits: all tests passed")
