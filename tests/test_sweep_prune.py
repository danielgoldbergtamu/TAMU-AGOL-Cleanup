"""The sweep's inbox prune (9 December 2026): files the daily run has taken in go, others stay for --keep-days,
and a part-written file goes after an hour."""
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "tools"))
os.environ.setdefault("AGOL_LEDGER_PG", "off")
import lifeboat_sweep  # noqa: E402


def touch(d, name, age_s=0):
    p = os.path.join(d, name)
    open(p, "wb").write(b"x")
    t = time.time() - age_s
    os.utime(p, (t, t))
    return p


def test_prune():
    with tempfile.TemporaryDirectory() as d:
        touch(d, "lifeboat-sweep_1_taken.duckdb")
        touch(d, "lifeboat-sweep_2_new.duckdb")
        touch(d, "lifeboat-sweep_3_old.duckdb", age_s=3 * 86400)
        touch(d, "lifeboat-sweep_4_fresh.duckdb.part")
        touch(d, "lifeboat-sweep_5_stale.duckdb.part", age_s=7200)
        touch(d, "lifeboat-check_6_workstation.duckdb")   # not the sweep's: never touched
        removed = lifeboat_sweep.prune(d, 2, taken={"lifeboat-sweep_1_taken.duckdb"})
        assert removed == 3, removed
        assert sorted(os.listdir(d)) == ["lifeboat-check_6_workstation.duckdb", "lifeboat-sweep_2_new.duckdb",
                                         "lifeboat-sweep_4_fresh.duckdb.part"], os.listdir(d)


if __name__ == "__main__":
    test_prune()
    print("ok")
