"""tools/ledger_pg.py (kubernetes-config#289 phase 5, D-0182): which ledger file is copied to Postgres and which of its
tables. Nothing here opens a tunnel or reaches the cluster.

    python tests/test_ledger_pg.py
"""
import os
import sys
import tempfile

import duckdb

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
import ledger_pg  # noqa: E402


def main():
    os.environ.pop("AGOL_LEDGER_PG", None)
    # only the workstation's own ledger is ever copied: never a test's, or another file given with --db
    assert ledger_pg.wanted(ledger_pg.LEDGER_DB)
    assert not ledger_pg.wanted(os.path.join(tempfile.gettempdir(), "lifeboat-check.duckdb"))
    assert not ledger_pg.wanted(None)
    os.environ["AGOL_LEDGER_PG"] = "off"
    assert not ledger_pg.wanted(ledger_pg.LEDGER_DB)
    os.environ.pop("AGOL_LEDGER_PG")
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "ledger.duckdb")
        with duckdb.connect(path) as con:
            con.execute("CREATE TABLE LIFEBOAT_AccountCheck (account VARCHAR)")
            # no ledger tables yet: nothing is pushed (an empty list would mean every table), and no tunnel is opened
            assert ledger_pg.ledger_tables(con) == []
            assert ledger_pg.push(con) is None and ledger_pg._state["proc"] is None
            con.execute("CREATE TABLE DELETE_Set (set_id VARCHAR)")
            con.execute("CREATE TABLE DELETE_Action (set_id VARCHAR)")
            con.execute("CREATE TABLE DELETEX (a INTEGER)")   # the underscore is literal, not "any one character"
            assert ledger_pg.ledger_tables(con) == ["DELETE_Action", "DELETE_Set"], ledger_pg.ledger_tables(con)
        assert ledger_pg.push_file(path) is None   # not the workstation's ledger: never copied
    print("ledger_pg: all tests passed")


if __name__ == "__main__":
    main()
