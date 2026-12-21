"""The site keeps each view's answer until the data changes (kubernetes-config#347, 21 December 2026): a kept answer is
served while the data version is the same, worked out again when it moves, kept per edition, and the memory it takes
stays under the cap, least recently used out first. Synthetic: no database. Run: python tests/test_web_cache.py
(needs fastapi and psycopg: the image build's test step)."""
import os
import sys
import threading
import time

os.environ.setdefault("SESSION_SECRET", "test-only")
os.environ.setdefault("AGOL_WEB_ENV", "development")
os.environ.setdefault("AUTH_DISABLED", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web"))
import app as web  # noqa: E402


def test_kept_until_version_moves():
    c, runs = web.ViewCache(1000), []
    work = lambda: runs.append(1) or b"x" * 10
    assert c.answer(("v", None, "full"), "t1", work) == b"x" * 10
    assert c.answer(("v", None, "full"), "t1", work) == b"x" * 10 and len(runs) == 1      # kept
    assert c.answer(("v", None, "published"), "t1", work) and len(runs) == 2              # editions apart
    c.answer(("v", None, "full"), "t2", work)
    assert len(runs) == 3 and set(c.entries) == {("v", None, "full")} and c.size == 10    # new data: the stale go


def test_bounded_lru():
    c = web.ViewCache(100)
    for k in "abc":
        c.answer(k, "t", lambda: b"x" * 40)
    assert list(c.entries) == ["b", "c"] and c.size == 80                                 # a went: least recent
    c.answer("b", "t", lambda: b"never")                                                  # b used: now most recent
    c.answer("d", "t", lambda: b"x" * 40)
    assert list(c.entries) == ["b", "d"] and c.size == 80
    c.answer("big", "t", lambda: b"x" * 101)                                              # larger than the cap: served, not kept
    assert "big" not in c.entries and c.size == 80


def test_nothing_kept_without_a_version_or_answer():
    c = web.ViewCache(100)
    assert c.answer("a", None, lambda: b"1") == b"1" and not c.entries
    assert c.answer("b", "t", lambda: None) is None and not c.entries


def test_one_at_a_time_per_entry():
    c, runs = web.ViewCache(100), []

    def slow():
        runs.append(1)
        time.sleep(0.2)
        return b"done"
    ts = [threading.Thread(target=c.answer, args=("a", "t", slow)) for _ in range(5)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(runs) == 1, runs                                                            # the others waited for it


class Cur:
    def __init__(self, tables, newest):
        self.tables, self.newest, self.sql = tables, newest, []

    def execute(self, sql, params=()):
        self.sql.append(sql)
        rows = [(t,) for t in params[0] if t in self.tables] if "to_regclass" in sql else [(self.newest,)]
        return type("R", (), {"fetchall": lambda s: rows, "fetchone": lambda s: rows[0]})()

    def close(self):
        pass


def test_version():
    cur = Cur({"public._pg_sync", "sweep._pg_sync"}, "2026-12-21 22:36:12")
    assert web.data_version(cur) == "2026-12-21 22:36:12"
    assert "sweep._pg_sync" in cur.sql[-1] and "ledger" not in cur.sql[-1]                # only the tables there are
    assert web.data_version(Cur(set(), None)) is None


def test_endpoint_serves_kept_answer():
    cur, runs = Cur({"public._pg_sync"}, "v1"), []
    web.serving_db = lambda: cur
    web._view_cache = web.ViewCache(10_000)
    web.queries.VIEWS["fake"] = lambda c, named: runs.append(named) or {"named": named}
    r1 = web.cached_view("fake", None, "full", lambda c: web.queries.VIEWS["fake"](c, named=True))
    r2 = web.cached_view("fake", None, "full", lambda c: web.queries.VIEWS["fake"](c, named=True))
    assert r1.body == r2.body == b'{"named":true}' and runs == [True]
    assert r1.headers["cache-control"] == "no-store" and r1.media_type == "application/json"
    cur.newest = "v2"
    web.cached_view("fake", None, "full", lambda c: web.queries.VIEWS["fake"](c, named=True))
    assert runs == [True, True]
    try:
        web.cached_view("none", None, "full", lambda c: None)
    except web.HTTPException as e:
        assert e.status_code == 404
    else:
        raise AssertionError("no data should be a 404")
    del web.queries.VIEWS["fake"]


if __name__ == "__main__":
    for name, fn in list(globals().items()):
        if name.startswith("test_"):
            fn()
    print("web cache: all tests passed")
