"""Checks how AGOL members in Entra are classified, to find people wrongly called not current (kubernetes-config#232).

Why: a member classified "no current affiliation" or "not in Entra" is flagged, reaches status 2 thirty days later,
and is proposed for removal. On 7 December 2026 the maintainer found a member in Entra, with a retired-faculty group,
called "no current affiliation"; retired faculty were then added to the current groups, and he asked for this audit
before any removal set is built (2A).

Reads only: an Entra lookup file (TAMU_AGOL_EntraID.py output), the member report it was made from, the reviewed list
of current groups (agol_db.current_groups) and, for the directory cross-check, SNAP_MemberStatus in the cluster's Postgres
(read-only, through tools/ledger_pg.py's kubectl tunnel; kubernetes-config#289 phase 6). Writes a folder of CSVs and summary.md under reports/ (git-ignored). The files name people: they
stay on the managed machine, never in a repository or an email. Changes nothing anywhere.

  1  groups_of_not_current.csv  every Entra group held by members in Entra but not current, with counts: a group
                                held by many of them may be a missing current-affiliation group (names: resolve the
                                ids with --group-names, a CSV of id,name, when one is at hand)
  2  directory_vs_entra.csv     students the directory lists, whose Entra classification is not current
  3  recent_signins.csv         not current, yet signed in to ArcGIS Online within 90 days (or a year)
  4  not_in_entra.csv           why each account was not found: login type, address tried, the _tamu suffix
  5  group_counts.csv           members found in Entra with few or no groups (a cut-off group list reads as departed)
  6  joined_after_lookup.csv    accounts created after the lookup ran (their classification is not yet known)
  7  hand_sample.csv            20 random members of each class, for the maintainer to check in the Entra portal

    python tools/classification_audit.py --lookup data/entra/AGOL_EntraID_Status_20261207.csv \\
        --members data/entra/members_20261207.csv
"""
import argparse
import datetime
import os
import sys

import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import agol_db as db  # noqa: E402

CLASSES = ["current", "no current affiliation", "not in Entra"]


def groups_of(v):
    return [g.strip().lower() for g in str(v or "").split(",") if g.strip() and str(v) != "nan"]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--lookup", required=True)
    ap.add_argument("--members", required=True)
    ap.add_argument("--serve", default="postgres", help="where SNAP_MemberStatus is read for the directory cross-check: "
                    "postgres (the default: the cluster's, through kubectl), none to skip it, or an older DuckDB copy")
    ap.add_argument("--group-names", help="CSV of id,name to name the groups")
    ap.add_argument("--out", help="folder (default reports/classification-audit_<date-time>)")
    ap.add_argument("--seed", type=int, default=20261207)
    args = ap.parse_args(argv)
    out = args.out or os.path.join(db.reports_dir(), f"classification-audit_{datetime.datetime.now():%Y%m%d-%H%M%S}")
    os.makedirs(out, exist_ok=True)

    with db.connect(read_only=True) as con:
        current = dict((i, n) for n, i in db.current_groups(con))
    e = pd.read_csv(args.lookup, dtype=str).fillna("")
    m = pd.read_csv(args.members, dtype=str).fillna("")
    e["key"], m["key"] = e["Username"].str.strip().str.lower(), m["Username"].str.strip().str.lower()
    df = m.merge(e.drop(columns=["Username"]), on="key", how="left", suffixes=("", "_entra"))
    df["groups"] = df["Groups"].map(groups_of)
    df["n_groups"] = df["groups"].map(len)
    found = df["EntraID_Status"].isin(["1", "True", "true"])
    df["class"] = [("current" if set(g) & set(current) else "no current affiliation") if f else "not in Entra"
                   for g, f in zip(df["groups"], found)]
    report_day = pd.to_datetime(df["Last Login Date"], errors="coerce").max().normalize()
    df["days_since_login"] = (report_day - pd.to_datetime(df["Last Login Date"], errors="coerce")).dt.days
    lines = [f"# Classification audit, {datetime.date.today()}", "",
             f"Lookup: {os.path.basename(args.lookup)} (updated {e['updated_date'].min()} to {e['updated_date'].max()}); "
             f"members: {os.path.basename(args.members)} ({len(m)}); current groups: {len(current)}.", "",
             "| class | members |", "|---|---|"] + [f"| {c} | {int((df['class'] == c).sum())} |" for c in CLASSES] + [""]

    # 1 groups held by members in Entra who are not current
    names = {}
    if args.group_names and os.path.exists(args.group_names):
        g = pd.read_csv(args.group_names, dtype=str).fillna("")
        names = dict(zip(g.iloc[:, 0].str.lower(), g.iloc[:, 1]))
    nc, cur = df[df["class"] == "no current affiliation"], df[df["class"] == "current"]
    count = lambda part: part["groups"].explode().value_counts()
    g1 = pd.DataFrame({"not_current_members": count(nc), "current_members": count(cur)}).fillna(0).astype(int)
    g1 = g1[g1["not_current_members"] > 0].sort_values("not_current_members", ascending=False)
    g1["share_of_not_current"] = (g1["not_current_members"] / max(len(nc), 1)).round(3)
    g1["name"] = [names.get(i, "") for i in g1.index]
    g1.index.name = "group_id"
    g1.to_csv(os.path.join(out, "groups_of_not_current.csv"))
    lines += ["## 1. Groups held by members in Entra who are not current", "",
              f"{len(nc)} members; {len(g1)} distinct groups. The 15 most held (name blank: not resolved yet):", "",
              "| group id | name | not current | current |", "|---|---|---|---|"]
    lines += [f"| {i} | {r['name']} | {r['not_current_members']} | {r['current_members']} |" for i, r in g1.head(15).iterrows()] + [""]

    # 2 the directory against Entra (students: the only members the directory capture describes)
    if args.serve != "none":
        if args.serve == "postgres":
            sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__))))
            import ledger_pg
            s, mark = ledger_pg.connect_read("agol classification audit"), "%s"
        else:
            import duckdb
            s, mark = duckdb.connect(args.serve, read_only=True), "?"
        run = s.execute("SELECT run_id FROM snap_memberstatus WHERE COALESCE(dir_classification, '') <> '' "
                        "ORDER BY run_id DESC LIMIT 1").fetchone()
        if run:
            cur = s.execute("SELECT lower(username) AS key, dir_classification, dir_classification_name, dir_college, dir_major_name "
                            f"FROM snap_memberstatus WHERE run_id = {mark} AND COALESCE(dir_classification, '') <> ''", [run[0]])
            d = pd.DataFrame(cur.fetchall(), columns=[c[0] for c in cur.description])
            j = d.merge(df[["key", "Username", "Name", "Email", "class", "n_groups", "Last Login Date"]], on="key", how="left")
            bad = j[j["class"] != "current"]
            bad.to_csv(os.path.join(out, "directory_vs_entra.csv"), index=False)
            lines += ["## 2. Students in the directory whose Entra classification is not current", "",
                      f"Directory capture {run[0]}: {len(d)} students; **{len(bad)} not current in Entra**.", "",
                      "| Entra class | students |", "|---|---|"]
            lines += [f"| {k} | {v} |" for k, v in bad["class"].fillna("not in the member report").value_counts().items()] + [""]

    # 3 recent sign-ins of members not current
    r3 = df[(df["class"] != "current") & (df["days_since_login"] <= 365)].sort_values("days_since_login")
    r3[["Username", "Name", "Email", "class", "Login Type", "Last Login Date", "days_since_login", "n_groups"]].to_csv(
        os.path.join(out, "recent_signins.csv"), index=False)
    lines += ["## 3. Not current, but signed in recently", "", "| class | within 90 days | within a year |", "|---|---|---|"]
    lines += [f"| {c} | {int(((r3['class'] == c) & (r3['days_since_login'] <= 90)).sum())} | {int((r3['class'] == c).sum())} |"
              for c in CLASSES[1:]] + [""]

    # 4 not in Entra: how each was looked for
    ni = df[df["class"] == "not in Entra"].copy()
    ni["suffix_tamu"] = ni["key"].str.endswith("_tamu")
    ni["email_domain"] = ni["Email"].str.lower().str.split("@").str[-1]
    ni["addresses_listed"] = ni["EmailsTried"].map(lambda v: len([x for x in str(v).split(",") if x.strip()]))
    ni["in_lookup"] = ni["EntraID_Status"] != ""
    ni[["Username", "Name", "Email", "Login Type", "IdP Username", "EmailsTried", "addresses_listed", "suffix_tamu", "email_domain",
        "in_lookup", "Last Login Date"]].to_csv(os.path.join(out, "not_in_entra.csv"), index=False)
    lines += ["## 4. Not in Entra: how they were looked for", "", f"{len(ni)} accounts. Each was searched by its addresses "
              "(EmailsTried), then by alias and by proxy address (TAMU_AGOL_EntraID.py). "
              f"Missing from the lookup file entirely: {int((~ni['in_lookup']).sum())}.", "",
              "| login type | _tamu suffix | accounts |", "|---|---|---|"]
    lines += [f"| {lt} | {sx} | {k} |" for (lt, sx), k in ni.groupby(["Login Type", "suffix_tamu"]).size().items()]
    lines += ["", "Most common address domains:", "", "| domain | accounts |", "|---|---|"]
    lines += [f"| {k} | {v} |" for k, v in ni["email_domain"].value_counts().head(10).items()] + [""]

    # 5 few or no groups
    inn = df[found]
    gc = inn["n_groups"].value_counts().sort_index()
    gc.rename("members").to_csv(os.path.join(out, "group_counts.csv"), index_label="groups")
    lines += ["## 5. Group counts of members found in Entra", "",
              f"With no groups at all: {int((inn['n_groups'] == 0).sum())}; with 1-3: {int(inn['n_groups'].between(1, 3).sum())}; "
              f"median {int(inn['n_groups'].median()) if len(inn) else 0}.", ""]

    # 6 joined after the lookup
    lookup_day = pd.to_datetime(e["updated_date"], errors="coerce").max()
    late = df[pd.to_datetime(df["Date Created"], errors="coerce") > lookup_day]
    late[["Username", "Name", "Email", "Date Created", "class"]].to_csv(os.path.join(out, "joined_after_lookup.csv"), index=False)
    lines += ["## 6. Joined after the lookup", "", f"{len(late)} accounts created after {lookup_day:%Y-%m-%d}.", ""]

    # 7 a hand sample
    sample = pd.concat([df[df["class"] == c].sample(min(20, int((df["class"] == c).sum())), random_state=args.seed) for c in CLASSES])
    sample["correct_yes_no"], sample["what_entra_shows"] = "", ""
    sample[["class", "Username", "Name", "Email", "Login Type", "Last Login Date", "n_groups", "correct_yes_no", "what_entra_shows"]].to_csv(
        os.path.join(out, "hand_sample.csv"), index=False)
    lines += ["## 7. Hand sample", "", "hand_sample.csv: 20 random members of each class. Check each in the Entra portal and fill in "
              "correct_yes_no and what_entra_shows.", ""]

    open(os.path.join(out, "summary.md"), "w", encoding="utf-8").write("\n".join(lines))
    print("\n".join(lines))
    print(out)
    return out


if __name__ == "__main__":
    main()
