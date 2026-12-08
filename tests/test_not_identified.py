"""Tests of the "not identified" class (the maintainer, 7 December 2026): an ArcGIS login whose only address is outside
the organization cannot be searched in Entra by its person, so not finding it is no evidence the person left. Such an
account is never flagged or moved on by the delete status, and delete_live holds its owner. Made-up accounts and
example.org / example.com addresses; nothing signs in anywhere.
Run: python tests/test_not_identified.py"""
import os
import sys
import tempfile

import duckdb
import pandas as pd

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def main():
    tmp = tempfile.mkdtemp()
    os.environ["AGOL_CONFIG_DIR"] = tmp
    os.environ["AGOL_REPORTS_DIR"] = tmp
    import agol_db as db
    import TAMU_AGOL_DeleteStatus as ds
    # after the import: its .env (override=True) would set the real ones
    os.environ.update(ORG_EMAIL_DOMAIN="example.org", AGOL_CONFIG_DIR=tmp, AGOL_REPORTS_DIR=tmp)

    # searched_as_org: an address at the domain or a subdomain counts; anything else, or nothing, does not
    assert db.searched_as_org("someone@example.org")
    assert db.searched_as_org("someone@gmail.example.com, someone@email.example.org")   # leak-check: allow
    assert not db.searched_as_org("someone@gmail.example.com")   # leak-check: allow
    assert not db.searched_as_org("someone@example.org.evil.example.com")
    assert not db.searched_as_org("")
    assert not db.searched_as_org(None)

    # a hand link to its owner
    with open(os.path.join(tmp, "account_owners.csv"), "w", encoding="utf-8") as f:
        f.write("account,owner,note,decided_on,decided_by\ntied_dev,tiedperson@example.org_ex,test,2026-12-07,test\n")

    ds.con = duckdb.connect()
    ds.con.execute("CREATE TABLE HIST_AccountNetIDs (Username VARCHAR, NetID VARCHAR, FirstSeen DATE, LastSeen DATE)")
    entra = pd.DataFrame([
        # an ArcGIS login with an outside address only, tied to nobody: not identified
        {"Username": "outside_dev", "EntraID_Status": 0, "Groups": "", "EmailsTried": "someone@gmail.example.com"},   # leak-check: allow
        # the same, already flagged and listed before this fix: left as it was, not moved on to 2
        {"Username": "outside_old", "EntraID_Status": 0, "Groups": "", "EmailsTried": "other@gmail.example.com"},   # leak-check: allow
        # searched by a TAMU-style address and not found: not in Entra, flagged as before
        {"Username": "gone@example.org_ex", "EntraID_Status": 0, "Groups": "", "EmailsTried": "gone@example.org"},
        # an outside address but tied by hand: its owner's status decides (the owner is not current here: flagged)
        {"Username": "tied_dev", "EntraID_Status": 0, "Groups": "", "EmailsTried": "tied@gmail.example.com"},   # leak-check: allow
        # nothing recorded as tried: not identified (the side that flags nothing)
        {"Username": "blank_dev", "EntraID_Status": 0, "Groups": "", "EmailsTried": None},
    ])
    old = pd.Timestamp("2026-10-01")
    status = pd.DataFrame([
        {"Username": "outside_dev", "DeleteStatus": 0, "FlagDate": pd.NaT, "DeleteDate": pd.NaT, "Override": False},
        {"Username": "outside_old", "DeleteStatus": 1, "FlagDate": old, "DeleteDate": pd.NaT, "Override": False},
        {"Username": "gone@example.org_ex", "DeleteStatus": 0, "FlagDate": pd.NaT, "DeleteDate": pd.NaT, "Override": False},
        {"Username": "tied_dev", "DeleteStatus": 0, "FlagDate": pd.NaT, "DeleteDate": pd.NaT, "Override": False},
        {"Username": "blank_dev", "DeleteStatus": 0, "FlagDate": pd.NaT, "DeleteDate": pd.NaT, "Override": False},
    ])
    os.environ["MAX_NEW_FLAG_FRACTION"] = "1"
    ds.Calculate_Delete_Status(status, entra, empty_users=[], dry_run=True)
    got = dict(zip(status["Username"], status["DeleteStatus"]))
    assert got["outside_dev"] == 0, got
    assert got["outside_old"] == 1, got          # held: not moved to 2 after 30 days
    assert got["blank_dev"] == 0, got
    assert got["gone@example.org_ex"] == 1, got  # a real "not in Entra" is still flagged
    assert got["tied_dev"] == 1, got             # tied to a person who is not current: flagged as theirs

    # delete_live holds an owner the site classes "not identified"
    from tools import delete_live

    class F(delete_live.Facts):
        def __init__(self, accounts):
            self.accounts, self.held = accounts, {}
    f = F({"outside_dev": {"classification": db.NOT_IDENTIFIED}, "gone@example.org_ex": {"classification": "not in Entra"}})
    assert f.hold("outside_dev") and "not identified" in f.hold("outside_dev")
    assert f.hold("gone@example.org_ex") is None
    print("test_not_identified: all passed")


if __name__ == "__main__":
    main()
