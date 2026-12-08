"""--handover-only takes in the hand-over and publishes, without building the dashboards (kubernetes-config#259).
    python tests/test_handover_only.py"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def main():
    tmp = tempfile.mkdtemp()
    os.environ.update({"AGOL_DUCKDB": os.path.join(tmp, "agol.duckdb"), "AGOL_REPORTS_DIR": os.path.join(tmp, "reports"),
                       "AGOL_OUTPUT_DIR": os.path.join(tmp, "out"), "AGOL_LIFEBOAT_INBOX": os.path.join(tmp, "inbox")})
    import pipeline_daily as p
    steps, taken = [], []
    p.step = lambda name, args, run: steps.append(name)
    p.lifeboat_results = lambda run: taken.append(run.run_id) or []
    p.publish_final = lambda: steps.append("final")
    sys.argv = ["pipeline_daily.py", "--handover-only"]
    p.main()
    assert taken, "the hand-over was not taken in"
    assert steps == ["publish-db", "final"], steps
    print("handover_only: all tests passed")


if __name__ == "__main__":
    main()
