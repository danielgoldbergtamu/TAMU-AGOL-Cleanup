"""The 30-day notice (D-0210, D-0211): the file's shape and batch id, the ledger's tables (tools/notice.py), and, against
a throwaway Postgres when the PG* variables are set, who is due (queries.notice_due). Synthetic data only.

    python tests/test_notice.py      (the Postgres part runs in the image build's test step)
"""
import datetime
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "dashboard"), os.path.join(ROOT, "tools")]
import duckdb  # noqa: E402
import queries  # noqa: E402
import notice  # noqa: E402

DAY = datetime.date(2026, 12, 21)
E = "@example.edu"


def recipient(acct, role="student", email=None, **kw):
    return {"role": role, "first_name": "F", "last_name": "L", "email": email or acct, "student_name": "F L", "student_email": acct,
            "agol_account": acct, "entra_status": "alumni", "items": 2, "groups_owned": 0, "feature_gb": 0.1234, "file_gb": 1.0,
            "supervisor_department": "", "_key": acct, **kw}


def test_file_shape_and_batch_id():
    rs = [recipient("b" + E), recipient("a" + E, "supervisor", "m" + E, supervisor_department="Dept"), recipient("a" + E)]
    rows = queries.notice_file_rows(rs)
    assert [(r["agol_account"], r["role"]) for r in rows] == [("a" + E, "student"), ("a" + E, "supervisor"), ("b" + E, "student")]
    assert rows[0]["feature_gb"] == "0.123" and rows[0]["items"] == "2" and all(isinstance(v, str) for r in rows for v in r.values())
    bid = queries.notice_batch_id(rows, DAY)
    assert notice.BATCH_RE.match(bid) and bid.startswith("N20261221-") and bid == queries.notice_batch_id(rows, "2026-12-21")
    assert queries.notice_batch_id(rows[:2], DAY) != bid
    text = queries.notice_csv(rows, bid)
    assert text.startswith("\ufeff" + ",".join(queries.NOTICE_COLUMNS) + "\r\n") and text.count("\r\n") == 4
    with tempfile.TemporaryDirectory() as d:
        p = os.path.join(d, "f.csv")
        open(p, "w", encoding="utf-8", newline="").write(text)
        got, file_rows, recips, sha = notice.read_file(p)          # read back: the same id
        assert got == bid and file_rows == rows and len(sha) == 64
        assert [r["role"] for r in recips] == ["student", "supervisor", "student"] and recips[1]["recipient_email"] == "m" + E
        open(p, "w", encoding="utf-8", newline="").write(text.replace("Dept", "Other"))   # edited: refused
        try:
            notice.read_file(p)
        except SystemExit as e:
            assert "changed after it was made" in str(e)
        else:
            raise AssertionError("an edited file must be refused")


def test_ledger_tables():
    with tempfile.TemporaryDirectory() as d:
        con = notice.connect(os.path.join(d, "ledger.duckdb"))
        bid = "N20261221-0123abcd"
        recips = [{"role": "student", "account_key": "a" + E, "recipient_email": "a" + E, "student_email": "a" + E,
                   "entra_status": "alumni", "items": 1, "groups_owned": 0, "feature_gb": 0.1, "file_gb": 0.0},
                  {"role": "supervisor", "account_key": "a" + E, "recipient_email": "m" + E, "student_email": "a" + E,
                   "entra_status": "alumni", "items": 1, "groups_owned": 0, "feature_gb": 0.1, "file_gb": 0.0}]
        assert notice.record_batch(con, bid, recips, "workstation export", "rule")[0] == 2
        for bad in (lambda: notice.record_batch(con, bid, recips, "x", "rule"),                         # recorded already
                    lambda: notice.record_batch(con, "N20261222-0123abce", recips[:1], "x", "rule"),    # account in a batch
                    lambda: notice.record_sent(con, bid, "2026-12-20", today=DAY),                       # before its lookup
                    lambda: notice.record_sent(con, bid, "2026-12-22", today=DAY),                       # in the future
                    lambda: notice.record_sent(con, "N20261221-ffffffff", "2026-12-21", today=DAY)):     # not recorded
            try:
                bad()
            except SystemExit:
                pass
            else:
                raise AssertionError("should be refused")
        assert notice.record_sent(con, bid, "2026-12-21", today=DAY) == datetime.date(2027, 1, 20)   # deadline: plus 30
        try:
            notice.record_sent(con, bid, "2026-12-21", today=DAY)
        except SystemExit as e:
            assert "already" in str(e)
        else:
            raise AssertionError("sent twice")
        assert notice.batches(con)[0][3:] == (1, 1, datetime.date(2026, 12, 21), datetime.date(2027, 1, 20))
        # the site's inbox copied in once (a DuckDB file stands in for Postgres's schema site_write)
        pg = duckdb.connect(os.path.join(d, "site.duckdb"))
        pg.execute("CREATE SCHEMA site_write")
        pg.execute("""CREATE TABLE site_write.notice_export (batch_id VARCHAR, exported_at TIMESTAMP, role VARCHAR, account_key VARCHAR,
                      recipient_email VARCHAR, student_email VARCHAR, entra_status VARCHAR, items INTEGER, groups_owned INTEGER,
                      feature_gb DOUBLE, file_gb DOUBLE, rule VARCHAR, recorded_by VARCHAR)""")
        pg.execute("CREATE TABLE site_write.notice_sent (batch_id VARCHAR, sent_on DATE, deadline DATE, recorded_at TIMESTAMP, recorded_by VARCHAR)")
        site = "N20261221-89abcdef"
        pg.execute("INSERT INTO site_write.notice_export VALUES (?, now(), 'student', ?, ?, ?, 'former student', 3, 1, 0.5, 0, 'rule', ?)",
                   [site, "b" + E, "b" + E, "b" + E, "boss" + E])
        pg.execute("INSERT INTO site_write.notice_sent VALUES (?, DATE '2026-12-21', DATE '2027-01-20', now(), ?)", [site, "boss" + E])
        pg.execute("INSERT INTO site_write.notice_sent VALUES (?, DATE '2026-12-21', DATE '2027-01-20', now(), ?)", [bid, "boss" + E])
        assert notice.pull(con, pg)[:2] == (1, 1)                  # the site's batch and its send; bid's send was the ledger's
        assert notice.pull(con, pg)[:2] == (0, 0)                  # once only
        got = {b[0]: b for b in notice.batches(con)}
        assert got[site][2] == "site" and got[site][5] == datetime.date(2026, 12, 21)
        assert con.execute("SELECT recorded_by, source FROM DELETE_NoticeSent WHERE batch_id = ?", [site]).fetchone() == ("site: boss" + E, "site")
        # an empty inbox, or none at all (the write path not set up), copies nothing
        assert notice.pull(con, duckdb.connect())[:2] == (0, 0)
        con.close()
        pg.close()


# ---- who is due, against Postgres (the image build's test step) ---------------------------------------------------
GROUPS = [("g-stu", "Affiliation - student", True), ("g-enr", "Affiliation - student:enrolled:current@example.edu", True),
          ("g-fut", "Affiliation - student:enrolled:future@example.edu", True), ("g-not", "Affiliation - student:notenrolled@example.edu", False),
          ("g-alu", "Affiliation - affiliate:alumni@example.edu", False), ("g-for", "Affiliation - affiliate:formerstudent@example.edu", False),
          ("g-emp", "Affiliation - employee", True)]
LEFT, LONG_AGO, NOW = "2026-12-18", "2026-11-01", "2026-12-21"
# account: (left group and when, groups held now, items, groups owned, protected)
ACCOUNTS = {
    "s1": (("g-stu", LEFT), ["g-alu"], 2, 0, ""),           # due, supervisor confirmed
    "s2": (("g-enr", "2026-12-16"), ["g-for"], 0, 1, ""),   # due (owns a group), supervisor not confirmed
    "s3": (("g-stu", LONG_AGO), ["g-alu"], 4, 0, ""),       # left too long ago
    "s4": (("g-stu", LEFT), ["g-alu", "g-fut"], 4, 0, ""),  # still enrolled (future)
    "s5": (("g-stu", LEFT), ["g-alu"], 0, 0, ""),           # owns nothing
    "s6": (("g-not", LEFT), ["g-alu"], 4, 0, ""),           # left only notenrolled
    "s7": (("g-stu", LEFT), ["g-alu"], 4, 0, "protected"),  # protected
    "s8": (("g-stu", LEFT), ["g-for"], 4, 0, ""),           # in an earlier batch
    "s9": (("g-stu", LEFT), [], 4, 0, ""),                  # neither alumni nor former student
    "m1": (None, ["g-emp"], 0, 0, ""),                      # a current supervisor's own account
}
MINE = ["public.agol_entraid_status", "public.dash_account", "public.hist_supervisors", "public.hist_personnames", "public.dash_names",
        "site.entra_membership", "site.entra_group"]


def build_pg(c):
    """The synthetic tables notice_due reads (c: an autocommit psycopg connection that may create them)."""
    c.execute("CREATE SCHEMA IF NOT EXISTS site; CREATE SCHEMA IF NOT EXISTS ledger; CREATE SCHEMA IF NOT EXISTS site_write")
    for t in MINE:
        c.execute(f"DROP TABLE IF EXISTS {t}")
    c.execute("CREATE TABLE site.entra_group (group_id text, name text, current_group boolean)")
    c.cursor().executemany("INSERT INTO site.entra_group VALUES (%s, %s, %s)", GROUPS)
    c.execute("CREATE TABLE site.entra_membership (key text, group_id text, first_seen date, last_seen date, held_now boolean)")
    c.execute("""CREATE TABLE public.dash_account (key text, "user" text, email text, items bigint, groups_owned bigint,
                 feature_gb double precision, file_gb double precision, protected text, classification text)""")
    c.execute("""CREATE TABLE public.agol_entraid_status (username text, email text, manageremail text, managerdepartment text,
                 groups text, updated_date timestamp, entraid_status boolean)""")
    for a, (left, now, items, owned, prot) in ACCOUNTS.items():
        k = a + E
        if left:
            c.execute("INSERT INTO site.entra_membership VALUES (%s, %s, DATE '2026-01-01', %s, false)", [k, left[0], left[1]])
        for g in now:
            c.execute("INSERT INTO site.entra_membership VALUES (%s, %s, DATE '2026-12-01', %s, true)", [k, g, NOW])
        c.execute("INSERT INTO public.dash_account VALUES (%s, %s, %s, %s, %s, 0.25, 0, %s, %s)",
                  [k, k, k, items, owned, prot, "current" if a == "m1" else "no current affiliation"])
        c.execute("INSERT INTO public.agol_entraid_status VALUES (%s, %s, %s, '', '', %s, true)",
                  [k, k, "m1" + E if a == "s4" else "", NOW])   # s4's manager is m1: m1 is named as a manager now
    c.execute("CREATE TABLE public.hist_supervisors (useremail text, manageremail text, managerdepartment text, userdepartment text, lastseen date)")
    c.cursor().executemany("INSERT INTO public.hist_supervisors VALUES (%s, %s, %s, '', %s)", [
        ("s1" + E, "m1" + E, "Dept One", "2026-10-01"), ("s2" + E, "m0" + E, "Old", "2026-01-01"),
        ("s2" + E, "m2" + E, "Dept Two", "2026-09-01"), ("s2" + E, "", "", "2026-12-01")])   # newest non-empty: m2
    c.execute("CREATE TABLE public.hist_personnames (email text, firstname text, lastname text, displayname text, lastseen date)")
    c.cursor().executemany("INSERT INTO public.hist_personnames VALUES (%s, %s, %s, '', %s)", [
        ("s1" + E, "Old", "Name", "2026-01-01"), ("s1" + E, "Ann", "One", "2026-12-01"), ("m1" + E, "Max", "Boss", "2026-12-01")])
    c.execute("CREATE TABLE public.dash_names (key text, name text)")
    c.execute("INSERT INTO public.dash_names VALUES (%s, 'Bo Two')", ["s2" + E])
    c.execute("DROP TABLE IF EXISTS ledger.delete_notice")
    c.execute("CREATE TABLE ledger.delete_notice (batch_id text, role text, account_key text, recipient_email text, entra_status text, "
              "items integer, exported_at timestamp, source text)")
    c.execute("INSERT INTO ledger.delete_notice VALUES ('N20261201-00000000', 'student', %s, %s, 'former student', 4, now(), 'workstation export')",
              ["s8" + E, "s8" + E])


def drop_pg(c):
    for t in MINE + ["ledger.delete_notice"]:
        c.execute(f"DROP TABLE IF EXISTS {t}")


def test_who_is_due_postgres():
    if not os.environ.get("PGHOST"):
        print("  (who is due: skipped, no PGHOST)")
        return
    import psycopg
    queries.lookups = lambda c, ids: {}   # the names and places for the page: other tables, other tests
    with psycopg.connect("", autocommit=True) as admin:
        build_pg(admin)
        try:
            with queries.connect("notice test") as c:
                due = queries.notice_due(c)
                assert due["lookup_day"] == "2026-12-21" and due["window_from"] == "2026-12-14"
                assert [x["agol_account"] for x in due["students"]] == ["s1" + E, "s2" + E], due["students"]
                assert due["candidates"] == 5 and due["excluded"] == {"owns_nothing": 1, "protected": 1, "already_noticed": 1}
                s1, s2 = due["students"]
                assert s1["entra_status"] == "alumni" and s2["entra_status"] == "former student"
                assert s1["supervisor"] == "m1" + E and s1["supervisor_confirmed"] and s1["supervisor_department"] == "Dept One"
                assert s2["supervisor"] == "m2" + E and not s2["supervisor_confirmed"]
                assert (s1["first_name"], s1["last_name"]) == ("Ann", "One") and (s2["first_name"], s2["last_name"]) == ("Bo", "Two")
                f = due["file_rows"]   # s1, s1's supervisor, s2 (s2's supervisor is not confirmed: not in the file)
                assert [(r["agol_account"], r["role"], r["email"]) for r in f] == [
                    ("s1" + E, "student", "s1" + E), ("s1" + E, "supervisor", "m1" + E), ("s2" + E, "student", "s2" + E)]
                assert f[1]["first_name"] == "Max" and f[1]["student_name"] == "Ann One" and f[1]["supervisor_department"] == "Dept One"
                assert due["batch_id"] == queries.notice_batch_id(f, DAY)
                assert queries.notice_due(c, window_days=60)["candidates"] == 6      # s3 is inside a wider window
                view = queries.notices(c, True)
                assert view["batches"][0]["batch_id"] == "N20261201-00000000" and view["batches"][0]["sent_on"] == ""
                assert queries.notices(c, False) is None                             # never in the published edition
                assert queries.notice_batch_state(c, "N20261201-00000000") == ("ledger", None)
                assert queries.notice_batch_state(c, due["batch_id"]) == (None, None)
        finally:
            if not os.environ.get("NOTICE_KEEP_TABLES"):
                drop_pg(admin)


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("notice: all tests passed")
