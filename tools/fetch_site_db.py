"""Copies the site's database (agol-serve.duckdb) from the cluster to this machine, for the live delete step
(`delete_ledger.py live --serve`, which refuses a copy not built from today's Entra lookup) and for dry runs.

Reads only: `kubectl exec` into the site's pod, reading the file in 10 MB pieces (a single stream of the whole file
breaks off part way, 7 December 2026), then compares the copy's SHA-256 with the pod's. The copy names people: it stays
on the managed machine (data/ is git-ignored), never in a repository or an email.

    python tools/fetch_site_db.py                    # writes data/agol-serve_<date>.duckdb and prints its path
"""
import argparse
import datetime
import hashlib
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agol_db as db  # noqa: E402

CHUNK_MB = 10


def kubectl(ns, *args, binary=False):
    r = subprocess.run(["kubectl", "-n", ns, *args], capture_output=True)
    if r.returncode != 0:
        raise SystemExit(f"kubectl {' '.join(args[:3])} failed: {r.stderr.decode(errors='replace').strip()[:300]}")
    return r.stdout if binary else r.stdout.decode().strip()


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--namespace", default="agol-cleanup")
    ap.add_argument("--path", default="/data/out/agol-serve.duckdb")
    ap.add_argument("--out", default=os.path.join(db.SCRIPT_DIR, "data", f"agol-serve_{datetime.date.today():%Y%m%d}.duckdb"))
    args = ap.parse_args(argv)
    ns = args.namespace
    pod = kubectl(ns, "get", "pod", "-l", "app=agol-web", "--field-selector=status.phase=Running", "-o", "jsonpath={.items[0].metadata.name}")
    if not pod:
        raise SystemExit("The site's pod is not running; nothing was copied.")
    size = int(kubectl(ns, "exec", pod, "--", "stat", "-c", "%s", args.path))
    want = kubectl(ns, "exec", pod, "--", "sha256sum", args.path).split()[0]
    tmp = args.out + ".part"
    h = hashlib.sha256()
    with open(tmp, "wb") as f:
        for i in range((size + CHUNK_MB * 2**20 - 1) // (CHUNK_MB * 2**20)):
            piece = kubectl(ns, "exec", pod, "--", "dd", f"if={args.path}", "bs=1M", f"skip={i * CHUNK_MB}", f"count={CHUNK_MB}",
                            "status=none", binary=True)
            f.write(piece)
            h.update(piece)
            print(f"  {min((i + 1) * CHUNK_MB, size // 2**20)} of {size // 2**20} MB", end="\r")
    print()
    if h.hexdigest() != want:
        os.remove(tmp)
        raise SystemExit("The copy differs from the site's file (it may have been rebuilt meanwhile). Run this again.")
    os.replace(tmp, args.out)
    print(f"copied and verified ({size // 2**20} MB, SHA-256 {want[:12]}...):")
    print(args.out)
    return args.out


if __name__ == "__main__":
    main()
