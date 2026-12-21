# File Name: agol_db.py
# Description: The pipeline's database: one DuckDB file, and where the pipeline keeps its other files.
# Date: 2026-10-20
#
# Replaces SQL Server (docs/data-model.md, section 7). DuckDB allows one writer at a time: a pipeline step opens
# the file read-write, and the web app opens it read-only. Every location can be set in the environment, so the
# same code runs on a workstation and in a container:
#
#   AGOL_DUCKDB       the database file             (default data/agol.duckdb)
#   AGOL_REPORTS_DIR  run folders and report files  (default reports/)
#   AGOL_CONFIG_DIR   reviewed lookup tables: department-to-unit, degree-to-department, college-level names
#                     (default private/config/; organization data, so never in the public repository)
#   AGOL_OUTPUT_DIR   the web app's read-only copy of the database, and last_run.json (default data/)
#
# In AGOL_CONFIG_DIR, account_owners.csv lists accounts the maintainer has tied to their owner by hand
# (account_owner_links): account, owner, note, decided_on, decided_by. protected_accounts.csv lists accounts that are
# never put up for deletion (protected_accounts): account, note, decided_on, decided_by.

import os
import re
import sys

import duckdb
import pandas as pd
from dotenv import load_dotenv

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
# The workstation's settings (.env beside this file, git-ignored), for every script that imports this module, so
# none can forget them and sign in some other way (21 October 2026: two tools did, and fell back to the
# maintainer's own administrator sign-in). Settings already in the environment win; the container has no .env.
load_dotenv(os.path.join(SCRIPT_DIR, ".env"), override=False)


OWNER_LINKS_FILE = "account_owners.csv"


def account_owner_links():
    """The accounts the maintainer has tied to their owner by hand (22 October 2026, Dan: e.g. a project's ArcGIS
    login belongs to the student who runs it), from AGOL_CONFIG_DIR/account_owners.csv: one row per account, with
    the owner (an account username or a NetID), a note saying how it is known, the date and who decided. A link
    counts fully: the account is its owner's, kept while the owner is current. Links do not expire; a row is
    removed to undo one. No file: no links."""
    import csv
    path = os.path.join(config_dir(), OWNER_LINKS_FILE)
    if not os.path.exists(path):
        return []
    links = []
    for row in csv.DictReader(open(path, encoding="utf-8-sig")):
        row = {k: (v or "").strip() for k, v in row.items() if k}
        if row.get("account") and row.get("owner"):
            links.append({**row, "account": row["account"].lower(), "owner": row["owner"].lower()})
    return links


NOT_IDENTIFIED = "not identified"


def searched_as_org(emails_tried, domain=None):
    """True when the Entra lookup searched at least one address at the organization's domain (or a subdomain, such as
    the old "email." student addresses) for this account. An ArcGIS login whose only address is outside the
    organization (a gmail address, say) can only be searched by that address; finding nothing then says nothing about
    the person, so the account is "not identified", never "not in Entra" (the maintainer, 7 December 2026: an
    account of a current person was flagged as not in Entra because its login used a gmail address). No domain
    configured, or nothing recorded as tried: False, the side that flags and deletes nothing."""
    domain = (domain or os.getenv("ORG_EMAIL_DOMAIN") or "").strip().lower()
    if not domain:
        return False
    for a in str(emails_tried or "").split(","):
        d = a.strip().lower().rpartition("@")[2]
        if "@" in a and (d == domain or d.endswith("." + domain)):
            return True
    return False


def classify(entra_status, groups, emails_tried, current_ids, tied=False):
    """An account's classification from one Entra lookup row: "current", "no current affiliation", "not in Entra" or
    NOT_IDENTIFIED. entra_status: EntraID_Status (1 when found); groups: the Groups column (ids, comma-separated);
    current_ids: the ids of the current-affiliation groups (current_groups); tied: the account is tied to a person (a
    NetID once matched, or account_owners.csv). The site (dashboard/build_dashboard_data.py) and the delete tools' recheck
    of a set's owners (tools/delete_live.py, kubernetes-config#345) both use it."""
    if str(entra_status).strip() not in ("1", "True"):
        # searched only by an address outside the organization, and tied to nobody: unknown, not absent
        if not searched_as_org(emails_tried) and not tied:
            return NOT_IDENTIFIED
        return "not in Entra"
    found = {x.strip().lower() for x in (groups or "").split(",") if x.strip()}
    return "current" if found & set(current_ids) else "no current affiliation"


CURRENT_GROUPS_FILE = "current_affiliation_groups.csv"
# Groups that count as current by their name, at every campus and agency (the maintainer, 7 December 2026, deciding
# kubernetes-config#249: "employee:*:active, member:instructor:current/future and student:enrolled are all groups
# that should be considered active"). The reviewed list named them only for some campuses, so Galveston instructors,
# TEES graduate assistants and AgriLife student workers were counted as having left. affiliate:* groups never match.
CURRENT_GROUP_PATTERNS = (r"^Affiliation - employee:[^:@]+:active@", r"^Affiliation - member:instructor:(current|future)@",
                          r"^Affiliation - student:enrolled:[^@]*@")


def reviewed_current_groups():
    """[(group name, group id (lower))] from AGOL_CONFIG_DIR/current_affiliation_groups.csv; none without the file."""
    import csv
    out = []
    path = os.path.join(config_dir(), CURRENT_GROUPS_FILE)
    if os.path.exists(path):
        for row in csv.DictReader(open(path, encoding="utf-8-sig")):
            row = {k: (v or "").strip() for k, v in row.items() if k}
            if row.get("ID"):
                out.append((row.get("Group Name", ""), row["ID"].lower()))
    return out


def current_by_name(name):
    """Whether a group's name says its members are current (CURRENT_GROUP_PATTERNS)."""
    import re
    return any(re.match(p, str(name or "")) for p in CURRENT_GROUP_PATTERNS)


def current_groups(con):
    """[(group name, group id (lower))] of the Entra groups whose members count as currently affiliated: from
    AGOL_CONFIG_DIR/current_affiliation_groups.csv, the reviewed list (7 December 2026: kept in the private repository
    so a change is reviewed and reaches the cluster with the other lookup tables), else the database's
    Whitelisted_EntraID_Groups table, which it replaces. Columns: Group Name, ID, added_on, said_by."""
    out = reviewed_current_groups()
    if not out and exists(con, "Whitelisted_EntraID_Groups"):
        out = [(str(n), str(i).strip().lower()) for n, i in con.execute('SELECT "Group Name", ID FROM Whitelisted_EntraID_Groups').fetchall()]
    # and every group whose name matches CURRENT_GROUP_PATTERNS, by the names the Entra lookups have recorded
    have = {i for _, i in out}
    for table, gid, name in (("HIST_EntraGroupNames", "GroupId", "Name"), ("ENTRA_Group", "group_id", "name")):
        if exists(con, table):
            for n, i in con.execute(f"SELECT DISTINCT {name}, {gid} FROM {table}").fetchall():
                i = str(i or "").strip().lower()
                if i and i not in have and current_by_name(n):
                    out.append((str(n), i))
                    have.add(i)
    return out


# Held owners (affiliate or member only in Entra; the maintainer, 7 December 2026): dashboard/entra_hold.py, kept apart
# so the site can use it without pandas.
sys.path.insert(0, os.path.join(SCRIPT_DIR, "dashboard"))
from entra_hold import HOLD_GROUPS, held_accounts  # noqa: E402,F401


PROTECTED_FILE = "protected_accounts.csv"


def protected_accounts():
    """{account (lower): its row} for the accounts the maintainer has protected (23 October 2026, Dan: an account
    "we should not auto delete"), from AGOL_CONFIG_DIR/protected_accounts.csv. A protected account's delete status is
    always 0 (kept), in a dry run and a real run, whatever its owner's status, and its layers cannot be selected for
    deletion on the site. Remove the row to undo. No file: none protected."""
    import csv
    path = os.path.join(config_dir(), PROTECTED_FILE)
    if not os.path.exists(path):
        return {}
    out = {}
    for row in csv.DictReader(open(path, encoding="utf-8-sig")):
        row = {k: (v or "").strip() for k, v in row.items() if k}
        if row.get("account"):
            out[row["account"].lower()] = row
    return out


def apply_owner_links(person_of, links=None):
    """{account (lower): person} with the maintainer's links applied last, so a link wins over the Entra match.
    The owner's person is the owner account's own person when known, else the owner itself without AGOL's
    _suffix (a NetID: the owner account's username without its suffix)."""
    for link in account_owner_links() if links is None else links:
        owner = link["owner"]
        person_of[link["account"]] = person_of.get(owner) or re.sub(r"(@[^@\s]+?)_[a-z0-9]+$", r"\1", owner)
    return person_of


def db_path():
    return os.environ.get("AGOL_DUCKDB") or os.path.join(SCRIPT_DIR, "data", "agol.duckdb")


def reports_dir():
    return os.environ.get("AGOL_REPORTS_DIR") or os.path.join(SCRIPT_DIR, "reports")


def config_dir():
    return os.environ.get("AGOL_CONFIG_DIR") or os.path.join(SCRIPT_DIR, "private", "config")


def output_dir():
    return os.environ.get("AGOL_OUTPUT_DIR") or os.path.join(SCRIPT_DIR, "data")


# The only privileges the service account may have: viewing users, groups and items (as administrator, which the
# organization reports need, and as user), and basemaps. Nothing that creates, changes, shares or deletes.
READ_ONLY_PRIVILEGES = frozenset({
    "portal:admin:viewUsers", "portal:admin:viewGroups", "portal:admin:viewItems",
    "portal:user:viewOrgUsers", "portal:user:viewOrgGroups", "portal:user:viewOrgItems",
    "premium:user:basemaps"})


class NotReadOnly(SystemExit):
    """The service account can do more than view: refuse to go on."""


def check_read_only(gis):
    """Refuses (NotReadOnly) unless the signed-in account's privileges are all in READ_ONLY_PRIVILEGES. Fails closed:
    any privilege not on the list stops the run, even one that only looks harmless (21 October 2026, Dan: deletes
    are only ever run deliberately, never automatically)."""
    me = gis.users.me
    extra = sorted(set(me.privileges or []) - READ_ONLY_PRIVILEGES)
    if extra:
        raise NotReadOnly(f"REFUSED: {me.username} (role {me.role}) can do more than view in ArcGIS Online: {', '.join(extra)}. "
                          "Nothing was read or changed. Put the account back on its read-only role.")
    return me


def agol_gis(personal=False, timeout=None):
    """Signs in to ArcGIS Online as the read-only service account (AGOL_USERNAME, AGOL_PASSWORD, at AGOL_URL,
    default https://www.arcgis.com), and refuses to go on unless the account can only view (check_read_only).
    Without those settings it refuses: it never falls back to another sign-in on its own.

    personal=True signs in with the ArcGIS Pro sign-in on this machine (GIS("home")), the maintainer's
    administrator account, instead. Only a tool the maintainer runs deliberately may ask for it; nothing in the
    pipeline does (CLAUDE.md, "Deleting")."""
    from arcgis.gis import GIS
    if personal:
        gis = GIS("home")
        print(f"connected to ArcGIS Online as {gis.users.me.username} (the ArcGIS Pro sign-in on this machine, asked for)")
        return gis
    user, password = os.environ.get("AGOL_USERNAME"), os.environ.get("AGOL_PASSWORD")
    if not (user and password):
        raise SystemExit("REFUSED: AGOL_USERNAME and AGOL_PASSWORD are not set (.env beside agol_db.py, or the "
                         "environment). Sign-in is only as the read-only service account; nothing was read.")
    # timeout: seconds per request (the library's default is 600, and an item whose service never answers held the
    # Lifeboat sweep for over 20 minutes, 7 December 2026)
    gis = GIS(os.environ.get("AGOL_URL") or "https://www.arcgis.com", user, password, **({"timeout": timeout} if timeout else {}))
    me = check_read_only(gis)
    print(f"connected to ArcGIS Online as {me.username} (read-only: {len(me.privileges)} view privileges, checked)")
    return gis


def connect(read_only=False, path=None):
    path = path or db_path()
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    return duckdb.connect(path, read_only=read_only)


def q(name):
    """A quoted identifier (table and column names contain spaces, dashes and #)."""
    return '"' + str(name).replace('"', '""') + '"'


def exists(con, name):
    return con.execute("SELECT COUNT(*) FROM information_schema.tables WHERE table_name = ?", [name]).fetchone()[0] > 0


def newest(con, prefix):
    """Newest dated table whose name is prefix + a date, e.g. newest(con, 'OrganizationMembers_')."""
    names = [r[0] for r in con.execute("SELECT table_name FROM information_schema.tables WHERE table_name LIKE ?",
                                       [prefix + "20%"]).fetchall() if re.fullmatch(re.escape(prefix) + r"\d{4}_\d{2}_\d{2}", r[0])]
    return max(names) if names else None


def tables_like(con, pattern):
    """Table names matching a regular expression, sorted."""
    return sorted(r[0] for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall() if re.fullmatch(pattern, r[0]))


def read(con, sql, params=None):
    return con.execute(sql, params or []).df()


def write(con, name, df, mode="replace", types=None):
    """Write a DataFrame to a table. mode: replace (the table becomes df) or append (columns matched by name).
    types: optional {column: DuckDB type} to cast to, e.g. {"updated_date": "TIMESTAMP"}."""
    con.register("_frame", df)
    try:
        cols = ", ".join(f"CAST({q(c)} AS {types[c]}) AS {q(c)}" if types and c in types else q(c) for c in df.columns)
        if mode == "replace" or not exists(con, name):
            con.execute(f"CREATE OR REPLACE TABLE {q(name)} AS SELECT {cols} FROM _frame")
        else:
            con.execute(f"INSERT INTO {q(name)} BY NAME SELECT {cols} FROM _frame")
    finally:
        con.unregister("_frame")


def columns(con, table):
    """[(name, DuckDB type)] in column order."""
    return [(r[0], r[1]) for r in con.execute(
        "SELECT column_name, data_type FROM information_schema.columns WHERE table_name = ? ORDER BY ordinal_position",
        [table]).fetchall()]
