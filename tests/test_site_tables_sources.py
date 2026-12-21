"""Which site tables are built again after a step (kubernetes-config#360, D-0207): those whose sources it copied."""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "tools"))
import pg_site_tables as st  # noqa: E402


def test_sources_read_off_the_sql():
    assert st.SOURCES["lifeboat_latest"] == {"lifeboat_check"}
    assert {"hist_organizationitems", "hist_organizationmembers", "delete_action", "delete_set"} <= st.SOURCES["removed_record"]
    assert st.SOURCES["entra_group"] == st.SOURCES["entra_membership"]   # one unit: the group table reads the other
    assert {"dash_account", "agol_entraid_status"} <= st.SOURCES["entra_group"]


def test_wanted():
    assert st.wanted(None) == set(st.SOURCES)
    assert st.wanted([]) == set()
    assert st.wanted(["ORGANIZATIONITEMS_2026_12_21", "CREDITS_Usage"]) == set()   # nothing the site builds from
    assert st.wanted(["SNAP_MemberStatus"]) == {"status_changes", "student_changes"}
    assert st.wanted(["LIFEBOAT_Check"]) == {"lifeboat_latest", "lifeboat_evidence", "removed_record"}
    assert st.wanted(["AGOL_EntraID_Status"]) == {"entra_membership", "entra_group"}


if __name__ == "__main__":
    test_sources_read_off_the_sql()
    test_wanted()
    print("site tables sources: all tests passed")
