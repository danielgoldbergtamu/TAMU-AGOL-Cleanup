"""Plan a set (kubernetes-config#331): the planner's tests must stay those of the delete tool's unreachable-owner path.

    python tests/test_plan.py
"""
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path[:0] = [ROOT, os.path.join(ROOT, "dashboard"), os.path.join(ROOT, "tools")]
import queries  # noqa: E402
import delete_live  # noqa: E402


def main():
    # the same constants as the delete tool
    assert queries.PLAN_LONG_GONE_YEARS == delete_live.LONG_GONE_YEARS
    assert queries.PLAN_TAMU_DOMAINS == delete_live.TAMU_DOMAINS
    # addresses: an SSO login is a TAMU address once its _suffix is taken off, as norm() does (made-up addresses)
    for a in ("a@tamu.edu", "b@email.tamu.edu", "c@tamus.edu", queries.norm("d@tamu.edu_tamu")):   # leak-check: allow
        assert queries._tamu(a) and delete_live.tamu_address(a), a
    for a in ("e@gmail.com", "f@nottamu.edu", "d@tamu.edu_tamu"):   # leak-check: allow
        assert not queries._tamu(a) and queries._tamu(a) == delete_live.tamu_address(a), a
    # why an item is left out: the backup first, then a current owner's item using it, then a group with a current member
    it = {"backup": "confirmed", "used_by_current": False, "group_ids": '["g1"]'}
    assert queries._plan_reason(it, set()) == ""
    assert queries._plan_reason(it, {"g1"}) == "shared with a group that has a current member"
    assert queries._plan_reason({**it, "used_by_current": True}, {"g1"}) == "used by a current owner's item"
    for b in ("failed", "missing", "not checked"):
        assert queries._plan_reason({**it, "backup": b}, set()) == "backup " + b
    assert queries._plan_reason({**it, "group_ids": None}, set()) == ""
    # registered with the site
    assert queries.VIEWS["plan"] is queries.plan and queries.KEYED_VIEWS["plan_items"] is queries.plan_items
    print("plan: all tests passed")


if __name__ == "__main__":
    main()
