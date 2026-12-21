"""The group inventory is taken weekly, not daily (D-0207, kubernetes-config#360): reuse the newest while it is younger
than AGOL_GROUPS_EVERY_DAYS, by age so a missed day never skips a week; --groups or AGOL_GROUPS_FORCE takes a new one."""
import datetime
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import pipeline_daily as p  # noqa: E402

NOW = datetime.datetime(2026, 12, 21, 6, 30)


def inv(days_old):
    return ("runs/x/groups", NOW - datetime.timedelta(days=days_old))


def test_reuse_while_young():
    assert p.groups_to_reuse(inv(1), NOW, 7) == inv(1)
    assert p.groups_to_reuse(inv(6.9), NOW, 7) == inv(6.9)


def test_new_when_a_week_old_or_more():
    assert p.groups_to_reuse(inv(7), NOW, 7) is None
    assert p.groups_to_reuse(inv(30), NOW, 7) is None   # missed runs: still only one new one, the next day


def test_new_when_none_yet():
    assert p.groups_to_reuse(None, NOW, 7) is None


def test_force_takes_a_new_one():
    assert p.groups_to_reuse(inv(1), NOW, 7, force=True) is None


def test_skip_reuses_any_age_and_fails_without_one():
    assert p.groups_to_reuse(inv(100), NOW, 7, skip=True) == inv(100)
    try:
        p.groups_to_reuse(None, NOW, 7, skip=True)
    except RuntimeError:
        pass
    else:
        raise AssertionError("--skip-groups without an inventory did not fail")


def test_every_days_setting():
    os.environ["AGOL_GROUPS_EVERY_DAYS"] = "3"
    try:
        assert p.groups_every_days() == 3.0
        os.environ["AGOL_GROUPS_EVERY_DAYS"] = "nonsense"
        assert p.groups_every_days() == 7.0
        os.environ["AGOL_GROUPS_EVERY_DAYS"] = "0"
        assert p.groups_to_reuse(inv(0.01), NOW, p.groups_every_days()) is None   # 0: every run, as before
    finally:
        del os.environ["AGOL_GROUPS_EVERY_DAYS"]


if __name__ == "__main__":
    test_reuse_while_young()
    test_new_when_a_week_old_or_more()
    test_new_when_none_yet()
    test_force_takes_a_new_one()
    test_skip_reuses_any_age_and_fails_without_one()
    test_every_days_setting()
    print("pipeline groups: all tests passed")
