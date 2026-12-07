"""Tests of agol_db.current_groups(): the reviewed list, plus every group whose name matches CURRENT_GROUP_PATTERNS
(the maintainer, 7 December 2026, kubernetes-config#249). Made-up group ids; nothing signs in anywhere.
Run: python tests/test_current_groups.py"""
import os
import sys
import tempfile

import duckdb

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def main():
    tmp = tempfile.mkdtemp()
    os.environ["AGOL_CONFIG_DIR"] = tmp
    with open(os.path.join(tmp, "current_affiliation_groups.csv"), "w", encoding="utf-8") as f:
        f.write("Group Name,ID,added_on,said_by\nAffiliation - employee,G-EMP,2026,test\n")
    import agol_db as db
    con = duckdb.connect()
    con.execute("CREATE TABLE HIST_EntraGroupNames (GroupId VARCHAR, Name VARCHAR)")
    names = {
        "G-EMP": "Affiliation - employee",
        "G-GV-INSTR": "Affiliation - member:instructor:current@gv.tamu.edu",   # current at another campus: leak-check: allow
        "G-GV-FUT": "Affiliation - member:instructor:future@gv.tamu.edu",      # leak-check: allow
        "G-TEES-GRA": "Affiliation - employee:graduateassistant:active@tees.edu",   # leak-check: allow
        "G-ENR-FUT": "Affiliation - student:enrolled:future@hsc.tamu.edu",          # leak-check: allow
        "G-TERM": "Affiliation - employee:staff:terminated@cs.tamu.edu",            # not current  leak-check: allow
        "G-COMPASS": "Affiliation - affiliate:compass-usa:active@cs.tamu.edu",      # affiliate: never by pattern  leak-check: allow
        "G-AFF": "Affiliation - affiliate",
        "G-ALUM": "Affiliation - affiliate:alumni@cs.tamu.edu",  # leak-check: allow
    }
    con.executemany("INSERT INTO HIST_EntraGroupNames VALUES (?, ?)", list(names.items()))
    got = {i for _, i in db.current_groups(con)}
    want = {"g-emp", "g-gv-instr", "g-gv-fut", "g-tees-gra", "g-enr-fut"}
    assert got == want, sorted(got ^ want)
    assert len(db.current_groups(con)) == len(want), "the reviewed list and the patterns do not repeat a group"
    print("current_groups: all tests passed")


if __name__ == "__main__":
    main()
