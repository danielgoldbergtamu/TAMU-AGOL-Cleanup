"""Which owners are held, not removed, by their Entra groups (the maintainer, 7 December 2026, kubernetes-config#249).
Used by the site (dashboard/queries.py), the delete tool (tools/delete_live.py, tools/delete_ledger.py) and agol_db.
Needs only duckdb, so the site can import it. con: a DuckDB connection, or a psycopg one on Postgres (the site and the
delete runs since phase 4 and 5 of kubernetes-config#289): the SQL here runs on both, names in lower case, no parameters."""


def _exists(con, name):
    return bool(con.execute("SELECT 1 FROM information_schema.tables WHERE lower(table_name) = "
                            "'" + name.lower().replace("'", "''") + "'").fetchone())


# Held, not removed (the maintainer, 7 December 2026): "It looks like the group affiliate is inconclusive for now, so we
# will have to move on. Treat members of this group with nothing else as holds for now. If they have anything else that
# gives us more evidence, we can use that evidence to decide." With his earlier rule, only owners known for certain to
# be gone, an account whose only Affiliation groups held now are these two is held (kubernetes-config#249).
HOLD_GROUPS = ("affiliation - affiliate", "affiliation - member")


def held_accounts(con):
    """{account key (lower): why} for the accounts held by HOLD_GROUPS: every "Affiliation - ..." group they are in now,
    by ENTRA_Membership and the groups' recorded names, is one of HOLD_GROUPS. Any other Affiliation group (former
    student, alumni, retired, terminated, current) is evidence, and such an account is decided by it, not held."""
    if not _exists(con, "entra_membership"):
        return {}
    names = {}
    for table, gid, name in (("hist_entragroupnames", "groupid", "name"), ("entra_group", "group_id", "name")):
        if _exists(con, table):
            for i, n in con.execute(f"SELECT {gid}, {name} FROM {table}").fetchall():
                if i and n:
                    names[str(i).strip().lower()] = str(n).strip()
    groups = {}
    for key, gid in con.execute("SELECT lower(key), lower(group_id) FROM entra_membership WHERE held_now").fetchall():
        n = names.get(gid, "")
        if n.lower().startswith("affiliation - "):
            groups.setdefault(key, set()).add(n.lower())
    return {k: hold_reason(g) for k, g in groups.items() if hold_reason(g)}


def hold_reason(group_names):
    """Why an account in these Entra groups (names; any case) is held, or None: when every "Affiliation - ..." group
    among them is one of HOLD_GROUPS. held_accounts and the delete tools' recheck of a set's owners (kubernetes-config#345)
    both use it."""
    g = {str(n).strip().lower() for n in group_names if str(n).strip().lower().startswith("affiliation - ")}
    if not g or not g <= set(HOLD_GROUPS):
        return None
    return ("affiliate only in Entra" if "affiliation - affiliate" in g else "member only in Entra") + ": held (7 December 2026)"
