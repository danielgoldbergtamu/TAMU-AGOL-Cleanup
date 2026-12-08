"""Tests of the Lifeboat check's per-item time budget and heartbeat (#277, Dan 8 December 2026: 1A, 2A). Nothing signs in.
Run: python tests/test_lifeboat_budget.py"""
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "tools"))
sys.path.insert(0, ROOT)


def main():
    import lifeboat_check as c

    # no deadline (the main thread's lists): every request goes through
    c._budget.deadline = None
    assert c.T("step", lambda: 7) == 7
    # within the budget: goes through
    c._budget.deadline, c._budget.hit = time.perf_counter() + 60, False
    assert c.T("step", lambda: 8) == 8 and not c._budget.hit
    # over it: refused at once, without calling, and marked
    called = []
    c._budget.deadline = time.perf_counter() - 1
    try:
        c.T("layer structure", lambda: called.append(1))
        raise AssertionError("not refused")
    except c.TooSlow as e:
        assert "layer structure" in str(e)
    assert not called and c._budget.hit
    c._budget.deadline = None
    assert c.STALL_SECONDS == 300 and c.ITEM_BUDGET_SECONDS < c.STALL_SECONDS

    # the heartbeat: forced writes land, unforced ones within 30 s do not
    path = os.path.join(tempfile.mkdtemp(), "live.json")
    os.environ["LIFEBOAT_HEARTBEAT"] = path
    c.beat(force=True, state="checking", done=1, running=[{"id": "x", "seconds": 90}], quiet_seconds=0)
    c.beat(state="checking", done=2)
    b = json.load(open(path, encoding="utf-8"))
    assert b["done"] == 1 and b["running"][0]["seconds"] == 90, b
    # an installer's "definition" is the installer: never downloaded (8 December 2026, 74 MB, 1,025 s)
    assert "Native Application Installer" in c.BINARY_TYPES and c.DEFINITION_MAX_BYTES == 20 * 1024 * 1024

    class Fake:
        id, owner, created, modified, typeKeywords, url, protected, content_status = "x" * 32, "o", 0, 0, [], None, False, ""
        def __init__(self, typ, size):
            self.type, self.size, self.got = typ, size, False
        def get_data(self, try_json=True):
            self.got = True
            return {}
    c.sharing_of = lambda item: ("private", [])
    for typ, size, read in [("Native Application Installer", 1000, False), ("Web Map", 50_000_000, False), ("Web Map", 5000, True)]:
        f = Fake(typ, size)
        c.item_facts(f)
        assert f.got is read, (typ, size)
    # --no-layer-checks: a feature service's layers are not read, so structure, counts and usable are not tested
    class FS(Fake):
        layers_read = False
        @property
        def layers(self):
            FS.layers_read = True
            return []
        tables = []
    c.LAYER_CHECKS = False
    f = FS("Feature Service", 1000)
    facts = c.item_facts(f)
    assert "layers" not in facts and not FS.layers_read
    c.LAYER_CHECKS = True
    c.item_facts(FS("Feature Service", 1000))
    assert FS.layers_read
    assert c.FULL_CHECK_VERSION > 0   # main() records a check without layer checks under -FULL_CHECK_VERSION

    # the delete run passes it to its recheck only when asked
    from tools import delete_live
    import inspect
    assert inspect.signature(delete_live.lifeboat_recheck).parameters["layer_checks"].default is True
    assert inspect.signature(delete_live.run).parameters["layer_checks"].default is True
    print("lifeboat budget: all tests passed")


if __name__ == "__main__":
    main()
