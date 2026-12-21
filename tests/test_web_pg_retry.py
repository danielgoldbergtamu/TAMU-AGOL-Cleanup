"""The site's Postgres session retries a request's first statement once on a connection that died (21 December 2026:
after a Postgres restart every worker thread failed one page with "The data could not be loaded")."""
import os
import sys

os.environ.setdefault("SESSION_SECRET", "test-only")
os.environ.setdefault("AGOL_WEB_ENV", "development")
os.environ.setdefault("AUTH_DISABLED", "1")
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "web"))
import psycopg  # noqa: E402
import app as web  # noqa: E402


class Con:
    def __init__(self, dead=False):
        self.dead, self.closed, self.broken, self.calls = dead, False, False, 0

    def execute(self, sql, *a, **kw):
        self.calls += 1
        if self.dead:
            self.broken = True
            raise psycopg.OperationalError("consuming input failed: SSL SYSCALL error: EOF detected")
        return sql


def test_first_statement_retried():
    fresh = Con()
    web.queries.connect = lambda name="agol site", **kw: fresh
    s = web._PgSession(Con(dead=True))
    assert s.execute("SELECT 1") == "SELECT 1" and fresh.calls == 1 and web._pg.con is fresh


def test_later_statement_not_retried():
    s = web._PgSession(Con())
    s.execute("SELECT 1")
    s.con.dead = True
    try:
        s.execute("SELECT 2")
    except psycopg.OperationalError:
        return
    raise AssertionError("a later statement was retried")


def test_live_connection_error_not_retried():
    class Bad(Con):
        def execute(self, sql, *a, **kw):
            raise psycopg.OperationalError("canceling statement due to statement timeout")   # connection still fine
    try:
        web._PgSession(Bad()).execute("SELECT 1")
    except psycopg.OperationalError:
        return
    raise AssertionError("an error on a live connection was retried")


if __name__ == "__main__":
    test_first_statement_retried()
    test_later_statement_not_retried()
    test_live_connection_error_not_retried()
    print("web pg retry: all tests passed")
