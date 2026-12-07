"""Names the Entra groups that the classification audit counts (kubernetes-config#232): the lookup stores only group ids.

Reads the audit's groups_of_not_current.csv, takes the groups held by at least --min members who are not current,
and asks Microsoft Graph for each one's display name, signed in as the maintainer in the browser (the same sign-in as
TAMU_AGOL_EntraID.py). Writes id,name,description to --out, for classification_audit.py --group-names. Reads only.

Graph names a group for an account allowed to read groups (GroupMember.Read.All or Group.Read.All, or a directory
role). If the sign-in does not grant it, the names stay blank and the tool says so; nothing else is affected.

    python tools/entra_group_names.py --audit reports/classification-audit_<date-time> --out data/entra/group_names.csv
"""
import argparse
import csv
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from dotenv import load_dotenv  # noqa: E402

load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"), override=True)
import TAMU_AGOL_EntraID as entra  # noqa: E402


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--audit", required=True, help="the audit's folder (with groups_of_not_current.csv)")
    ap.add_argument("--min", type=int, default=10, help="name groups held by at least this many members not current")
    ap.add_argument("--out", required=True)
    ap.add_argument("--sign-in", action="store_true", help="sign in in the browser even if a saved sign-in works")
    args = ap.parse_args(argv)
    rows = list(csv.DictReader(open(os.path.join(args.audit, "groups_of_not_current.csv"), encoding="utf-8")))
    ids = [r["group_id"] for r in rows if int(r["not_current_members"]) >= args.min]
    print(f"{len(ids)} groups held by at least {args.min} members who are not current")
    entra.SCOPES = "https://graph.microsoft.com/User.Read.All https://graph.microsoft.com/GroupMember.Read.All offline_access"
    auth = entra.GraphAuth(os.environ["ENTRA_TENANT"], os.environ["ENTRA_CLIENT_ID"])
    auth.sign_in(fresh=args.sign_in)
    specs = {f"g{i}": {"url": f"/groups/{gid}?$select=id,displayName,description"} for i, gid in enumerate(ids)}
    results = entra.run_all(auth, specs, 4, "group names")
    named, out = 0, []
    for i, gid in enumerate(ids):
        status, body = results.get(f"g{i}", (None, {}))
        name = (body or {}).get("displayName", "") if status == 200 else ""
        named += bool(name)
        out.append({"id": gid, "name": name, "description": (body or {}).get("description", "") if status == 200 else f"(Graph {status})"})
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)
    with open(args.out, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["id", "name", "description"])
        w.writeheader()
        w.writerows(out)
    print(f"named {named} of {len(ids)}; wrote {args.out}")
    if not named:
        print("No names: the sign-in may not allow reading groups (GroupMember.Read.All). Nothing else is affected.")


if __name__ == "__main__":
    main()
