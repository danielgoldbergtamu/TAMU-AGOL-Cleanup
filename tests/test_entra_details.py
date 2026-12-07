"""Tests of the Entra job details (kubernetes-config#252): the lookup's .people.csv detail rows are recorded in
HIST_EntraUserDetails with first and last seen, a changed value is a new row, and re-recording adds nothing.
Made-up accounts; nothing signs in anywhere. Run: python tests/test_entra_details.py"""
import csv
import os
import sys
import tempfile
from datetime import date

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def write_lookup(folder, name, details):
    path = os.path.join(folder, name + ".csv")
    with open(path, "w", newline="", encoding="utf-8") as fh:
        fh.write('"Username","Email","Name","EmailsTried","EntraID_Status","ManagerEmail","ManagerDepartment","UserDepartment",'
                 '"WorkingEmail","Groups","updated_date"\n')
    with open(os.path.splitext(path)[0] + ".people.csv", "w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh, quoting=csv.QUOTE_ALL)
        w.writerow(["kind", "key", "first", "last", "display"])
        w.writerows([["detail", u, f, v, ""] for u, f, v in details])
    return path


def main():
    tmp = tempfile.mkdtemp()
    os.environ["AGOL_DUCKDB"] = os.path.join(tmp, "t.duckdb")
    import TAMU_AGOL_EntraID as E
    import duckdb

    with duckdb.connect(os.environ["AGOL_DUCKDB"]) as c:   # the job's database already has this one
        c.execute("""CREATE TABLE HIST_Supervisors (UserEmail VARCHAR, ManagerEmail VARCHAR, ManagerDepartment VARCHAR,
                     UserDepartment VARCHAR, FirstSeen DATE, LastSeen DATE, Sightings INTEGER, Sources VARCHAR, LoadedDate TIMESTAMP)""")
    assert E.detail_value({"accountEnabled": False}, "accountEnabled") == "false"
    assert E.detail_value({"jobTitle": None}, "jobTitle") == ""
    assert E.detail_value({"jobTitle": " Lecturer "}, "jobTitle") == "Lecturer"
    assert "jobTitle" in E.USER_FIELDS and "department" in E.USER_FIELDS

    first = write_lookup(tmp, "a", [("Person.One@example.edu_org", "jobTitle", "Lecturer"), ("person.one@example.edu_org", "accountEnabled", "true")])
    E.record_history_from_files(first, date(2026, 12, 7))
    E.record_history_from_files(first, date(2026, 12, 7))   # the same lookup again adds nothing
    second = write_lookup(tmp, "b", [("person.one@example.edu_org", "jobTitle", "Retired"), ("person.one@example.edu_org", "accountEnabled", "true")])
    E.record_history_from_files(second, date(2026, 12, 14))

    con = duckdb.connect(os.environ["AGOL_DUCKDB"], read_only=True)
    got = con.execute("SELECT Username, Field, Value, FirstSeen, LastSeen FROM HIST_EntraUserDetails ORDER BY Field, FirstSeen").fetchall()
    want = [("person.one@example.edu_org", "accountEnabled", "true", date(2026, 12, 7), date(2026, 12, 14)),
            ("person.one@example.edu_org", "jobTitle", "Lecturer", date(2026, 12, 7), date(2026, 12, 7)),
            ("person.one@example.edu_org", "jobTitle", "Retired", date(2026, 12, 14), date(2026, 12, 14))]
    assert got == want, got
    print("entra details: all tests passed")


if __name__ == "__main__":
    main()
