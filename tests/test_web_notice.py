"""The Notices page's endpoints (D-0211): the CRM file, and "Mark as sent", the site's one write, which must fail closed:
only a maintainer, only from the site's own page (Origin, JSON, the session's token), only when the write role is set
up, a batch only once, and a batch it has not seen only while the list due now still makes that batch id.

Needs fastapi, httpx and a throwaway Postgres (the PG* variables): the image build's test step.
    python tests/test_web_notice.py
"""
import os
import sys

os.environ.setdefault("SESSION_SECRET", "test-only")
os.environ.setdefault("AGOL_WEB_ENV", "development")
os.environ.setdefault("AUTH_DISABLED", "1")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [os.path.join(ROOT, "web"), os.path.join(ROOT, "tests")]
import app as web  # noqa: E402
import test_notice  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

ME = "local test (sign-in off)"   # who the site thinks is signed in with sign-in off
SITE = "http://testserver"


def post(client, body, token="", origin=SITE, json_body=True):
    headers = {"X-CSRF-Token": token}
    if origin:
        headers["Origin"] = origin
    if json_body:
        return client.post("/api/v1/notice-sent", json=body, headers=headers)
    return client.post("/api/v1/notice-sent", content=str(body), headers={**headers, "Content-Type": "text/plain"})


def site_write_tables(c):
    sql = open(os.path.join(ROOT, "deploy", "postgres", "site_write.sql"), encoding="utf-8").read()
    c.execute("DROP SCHEMA IF EXISTS site_write CASCADE")
    sql = "\n".join(x.split("--")[0] for x in sql.splitlines())   # comments out
    for stmt in sql.split(";"):
        body = stmt.strip()
        if body.startswith(("CREATE SCHEMA", "CREATE TABLE")):   # the role and its grants are the cluster's
            c.execute(body)


def test_closed_without_setup():
    web.MAINTAINER_EMAILS, web.SITE_WRITE_USER, web.SITE_WRITE_PASSWORD = set(), "", ""
    client = TestClient(web.app)
    assert post(client, {"batch_id": "N20261221-0123abcd", "sent_on": "2026-12-21"}).status_code == 403   # not a maintainer
    web.MAINTAINER_EMAILS = {ME}
    assert post(client, {"batch_id": "N20261221-0123abcd", "sent_on": "2026-12-21"}).status_code == 403   # no token
    assert web.is_maintainer({"email": ME}) and not web.is_maintainer({"email": ME, "email_verified": False})
    assert not web.is_maintainer({"email": "someone" + test_notice.E})


def test_mark_as_sent_postgres():
    if not os.environ.get("PGHOST"):
        print("  (mark as sent: skipped, no PGHOST)")
        return
    import psycopg
    web.queries.lookups = lambda c, ids: {}   # the page's names and places: other tables, other tests
    with psycopg.connect("", autocommit=True) as admin:
        test_notice.build_pg(admin)
        site_write_tables(admin)
        try:
            web.MAINTAINER_EMAILS = {ME}
            web.SITE_WRITE_USER, web.SITE_WRITE_PASSWORD = "", ""
            client = TestClient(web.app)
            w = client.get("/api/v1/notice-write").json()
            assert not w["can_write"] and w["token"] is None and "not set up" in w["why"]   # no write role: no button
            web.SITE_WRITE_USER, web.SITE_WRITE_PASSWORD = os.environ["PGUSER"], os.environ["PGPASSWORD"]
            w = client.get("/api/v1/notice-write").json()
            assert w["can_write"] and w["token"], w
            tok = w["token"]
            # the file: the list due now, its batch id on every row; downloading records nothing
            f = client.get("/api/v1/notice-csv")
            assert f.status_code == 200 and f.headers["content-type"].startswith("text/csv")
            lines = f.content.decode("utf-8-sig").splitlines()
            bid = lines[1].split(",")[0]
            assert lines[0].split(",") == web.queries.NOTICE_COLUMNS and len(lines) == 4 and bid in f.headers["content-disposition"]
            assert admin.execute("SELECT COUNT(*) FROM site_write.notice_export").fetchone()[0] == 0
            ok = {"batch_id": bid, "sent_on": "2026-12-21"}
            assert post(client, ok, tok, origin="https://elsewhere.example.com").status_code == 403    # another site
            assert post(client, ok, tok, origin=None).status_code == 403                               # no origin
            assert post(client, ok, "wrong").status_code == 403                                        # wrong token
            assert post(client, ok, tok, json_body=False).status_code in (403, 422)                    # not JSON
            assert post(client, {**ok, "batch_id": "x"}, tok).status_code == 400
            assert post(client, {**ok, "sent_on": "2999-01-01"}, tok).status_code == 400               # in the future
            assert post(client, {**ok, "sent_on": "2026-12-01"}, tok).status_code == 400               # before the lookup
            assert post(client, {**ok, "batch_id": "N20261221-ffffffff"}, tok).status_code == 409      # not the list due now
            assert admin.execute("SELECT COUNT(*) FROM site_write.notice_sent").fetchone()[0] == 0
            r = post(client, ok, tok)
            assert r.status_code == 200 and r.json() == {"batch_id": bid, "sent_on": "2026-12-21", "deadline": "2027-01-20",
                                                         "recorded": "batch and send"}, r.text
            assert admin.execute("SELECT COUNT(*), COUNT(*) FILTER (WHERE role = 'supervisor') FROM site_write.notice_export "
                                 "WHERE batch_id = %s AND recorded_by = %s", [bid, ME]).fetchone() == (3, 1)
            assert post(client, ok, tok).status_code == 409                                            # once only
            # a batch the ledger has: only its send is recorded
            r = post(client, {"batch_id": "N20261201-00000000", "sent_on": "2026-12-02"}, tok)
            assert r.status_code == 200 and r.json()["recorded"] == "send", r.text
            # those students are noticed now: nobody is due, and the page shows both batches sent
            assert client.get("/api/v1/notice-csv").status_code == 404
            with web.queries.connect("notice test") as c:
                v = web.queries.notices(c, True)
            assert v["students"] == [] and v["excluded"]["already_noticed"] == 3
            got = {b["batch_id"]: b for b in v["batches"]}
            assert got[bid]["recorded_in"] == "site" and got[bid]["deadline"] == "2027-01-20"
            assert got["N20261201-00000000"]["recorded_in"] == "ledger" and got["N20261201-00000000"]["sent_recorded_in"] == "site"
        finally:
            test_notice.drop_pg(admin)
            admin.execute("DROP SCHEMA IF EXISTS site_write CASCADE")


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    print("web notice: all tests passed")
