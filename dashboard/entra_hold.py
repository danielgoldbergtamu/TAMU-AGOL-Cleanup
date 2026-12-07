"""Which owners are held, not removed, by their Entra groups (the maintainer, 7 December 2026, kubernetes-config#249).
Used by the site (dashboard/queries.py), the delete tool (tools/delete_live.py, tools/delete_ledger.py) and agol_db.
Needs only duckdb, so the site can import it."""


def _exists(con, name):
    return bool(con.execute("SELECT 1 FROM information_schema.tables WHERE table_name = ?", [name]).fetchone())


# Held, not removed (the maintainer, 7 December 2026): "It looks like the group affiliate is inconclusive for now, so we
# will have to move on. Treat members of this group with nothing else as holds for now. If they have anything else that
# gives us more evidence, we can use that evidence to decide." With his earlier rule, only owners known for certain to
# be gone, an account whose only Affiliation groups held now are these two is held (kubernetes-config#249).
HOLD_GROUPS = ("affiliation - affiliate", "affiliation - member")


def held_accounts(con):
    """{account key (lower): why} for the accounts held by HOLD_GROUPS: every "Affiliation - ..." group they are in now,
    by ENTRA_Membership and the groups' recorded names, is one of HOLD_GROUPS. Any other Affiliation group (former
    student, alumni, retired, terminated, current) is evidence, and such an account is decided by it, not held."""
    if not _exists(con, "ENTRA_Membership"):
        return {}
    names = {}
    for table, gid, name in (("HIST_EntraGroupNames", "GroupId", "Name"), ("ENTRA_Group", "group_id", "name")):
        if _exists(con, table):
            for i, n in con.execute(f"SELECT {gid}, {name} FROM {table}").fetchall():
                if i and n:
                    names[str(i).strip().lower()] = str(n).strip()
    groups = {}
    for key, gid in con.execute("SELECT lower(key), lower(group_id) FROM ENTRA_Membership WHERE held_now").fetchall():
        n = names.get(gid, "")
        if n.lower().startswith("affiliation - "):
            groups.setdefault(key, set()).add(n.lower())
    return {k: ("affiliate only in Entra" if "affiliation - affiliate" in g else "member only in Entra") + ": held (7 December 2026)"
            for k, g in groups.items() if g <= set(HOLD_GROUPS)}
