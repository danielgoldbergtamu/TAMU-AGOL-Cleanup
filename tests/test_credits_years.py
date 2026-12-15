"""Use other than storage, by year (kubernetes-config#341): dashboard/queries.nonstorage_years, on made-up figures.

    python tests/test_credits_years.py
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "dashboard")]
import queries  # noqa: E402


def full(month):
    return queries._month_days(month)


def main():
    # calendar and fiscal year of a month
    assert queries._year_keys("2025-08") == [("calendar", "2025"), ("fiscal", "FY2025")]
    assert queries._year_keys("2025-09") == [("calendar", "2025"), ("fiscal", "FY2026")]
    assert queries._year_days("calendar", "2024") == 366 and queries._year_days("fiscal", "FY2026") == 365
    assert full("2024-02") == 29 and full("2025-12") == 31

    # every month of 2025 taken day by day at 100 credits, except February's spike and December, which only a report has
    months = [f"2025-{m:02d}" for m in range(1, 13)]
    taken = {m: full(m) for m in months if m != "2025-12"}
    taken["2026-01"] = 10                                         # partial: no report for it yet
    daily_total = {m: 100.0 for m in taken}
    daily_total["2025-02"] = 5000.0
    daily_svc = {m: {"Geocoding": 60.0, queries.TILE_GENERATION: 40.0} for m in taken}
    daily_svc["2025-02"] = {"GeoEnrichment": 4990.0, "Geocoding": 9.0}    # 1 credit the services miss: "Other"
    report_svc = {"2025-12": {"Geocoding": 70.0, "Spatial Analysis": 50.0},
                  "2025-03": {"Geocoding": 999.0}}                       # a fully taken month keeps the daily use
    rows = [("2025-02", "a_user", "GeoEnrichment", 4990.0, "2025-02-03", "2025-02-04"),
            ("2025-03", "a_user", "Geocoding", 5.0, "2025-03-01", "2025-03-01"),
            ("2025-10", "b_user", "Geocoding", 7.0, "2025-10-02", "2025-10-09"),
            ("2025-10", "", "Geocoding", 3.0, "2025-10-02", "2025-10-02")]       # the organization's own: left out
    out = queries.nonstorage_years(taken, daily_total, daily_svc, report_svc, rows, {"a_user": "current"})
    years = {(y["kind"], y["year"]): y for y in out["years"]}

    cal = years[("calendar", "2025")]
    assert cal["total"] == 100 * 10 + 5000 + 120, cal["total"]
    assert cal["days"] == 365 and cal["complete"]
    assert cal["one_off"] == ["2025-02"] and cal["without_one_off"] == 1120
    assert cal["sources"] == {"daily": 11, "report": 1, "partial": 0}
    svc = {s["service"]: s["credits"] for s in cal["services"]}
    assert svc["GeoEnrichment"] == 4990 and svc["Other"] == 1 and svc["Spatial Analysis"] == 50
    assert svc["Geocoding"] == 60 * 10 + 9 + 70, svc                         # March from daily use, not its report
    assert [s["service"] for s in cal["services"]][0] == "GeoEnrichment"     # largest first

    c26 = years[("calendar", "2026")]
    assert c26["sources"] == {"daily": 0, "report": 0, "partial": 1} and c26["days"] == 10 and not c26["complete"]
    assert c26["one_off"] == []                                              # a partial month is never a one-off

    fy25 = years[("fiscal", "FY2025")]                                       # Jan to Aug 2025: incomplete
    assert fy25["days"] == sum(full(m) for m in months[:8]) and not fy25["complete"]
    fy26 = years[("fiscal", "FY2026")]                                       # Sep 2025 to Jan 2026 (partial)
    assert fy26["total"] == 100 * 3 + 120 + 100 and fy26["one_off"] == []
    assert out["median_month"] == 100 and out["one_off_factor"] == queries.ONE_OFF_FACTOR

    # accounts: each year's, the organization's own row left out, the largest service and the days of use
    acc = {(a["kind"], a["year"], a["username"]): a for a in out["accounts"]}
    a = acc[("calendar", "2025", "a_user")]
    assert a["total"] == 4995 and a["largest"] == "GeoEnrichment" and a["classification"] == "current"
    assert a["first_day"] == "2025-02-03" and a["last_day"] == "2025-03-01"
    assert ("fiscal", "FY2026", "b_user") in acc and acc[("fiscal", "FY2026", "b_user")]["classification"] == ""
    assert not any(k[2] == "" for k in acc)
    # the storage service types never count as use
    assert "features" in queries.CREDIT_STORAGE_STYPES and queries.credit_service("geoenrich") == "GeoEnrichment"
    assert queries.credit_service("unknown_type") == "unknown_type"
    print("credits years: all tests passed")


if __name__ == "__main__":
    main()
