# File Name: TAMU_AGOL_DeleteStatus.py
# Decription: This script accesses the AGOL database and calculates which items should be flagged and deleted
#             based on their EntraID status and updated dates. When a user is flagged for deletion, their 
#             on-file email is contacted as well as their supervisor if applicable.
#             Delete Statuses:
#             0 - No action needed
#             1 - User is flagged for deletion, email sent to user & supervisor
#             2 - User has been flagged for 30 days, user & content should be deleted and email sent to user & supervisor
# Author: Dalton Peterson
# Date: 2026-04-02


import pandas as pd

import datetime
import os

from os import getenv
from dotenv import load_dotenv

from agol_db import apply_owner_links, connect, searched_as_org, current_groups as db_current_groups, exists, protected_accounts, q, read, reports_dir, write
from TAMU_AGOL_UserQuotas import collect_table_names
from TAMU_AGOL_Runs import Run


# GLOBAL VARIABLES & INITIALIZATION
############################################################################################

CURRENT_DATE = datetime.datetime.now().date()
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(SCRIPT_DIR, '.env')

load_dotenv(dotenv_path=ENV_PATH, override=True)


# The database connection of this run (DuckDB, agol_db.py), opened in main()
con = None


SENDER_EMAIL = getenv("SENDER_EMAIL")
SENDER_PASSWORD = getenv("SENDER_PASSWORD") 

SMTP_PORT = getenv("SMTP_PORT")
SMTP_SERVER = getenv("SMTP_SERVER")

DELETE_STATUS_TABLE_NAME = getenv("DELETE_STATUS_TABLE_NAME") or "DeleteStatus"
WHITELISTED_ENTRAID_GROUPS_TABLE_NAME = getenv("WHITELISTED_ENTRAID_GROUPS_TABLE_NAME") or "Whitelisted_EntraID_Groups"


# FUNCTIONS
#############################################################################################


# HELPER FUNCTIONS


def deletestatus_sql_datatypes():
    """Column types of the DeleteStatus table (DuckDB)."""
    return {'Username': 'VARCHAR', 'Name': 'VARCHAR', 'WorkingEmail': 'VARCHAR', 'ManagerEmail': 'VARCHAR',
            'DeleteStatus': 'INTEGER', 'FlagDate': 'TIMESTAMP', 'DeleteDate': 'TIMESTAMP', 'Override': 'BOOLEAN',
            'updated_date': 'TIMESTAMP'}


def collect_entraid_table_name():
    """This function collects the name of the most recent EntraID status table from the DB.
    Returns:
        entraid_table_name (str): The name of the most recent EntraID status table.
    """
    return "AGOL_EntraID_Status" if exists(con, "AGOL_EntraID_Status") else None

def get_empty_users(member_table_name, item_table_name):
    """Users who own no items, sign in with a NetID (enterprise login) and own no groups: the empty accounts
    that may go straight to status 2 once the lookup shows the person has left.
    Returns:
        empty_users (list): usernames meeting all three conditions.
    """
    print('Querying database for empty NetID accounts that own no groups...')

    query = f"""
    SELECT m.Username
    FROM {q(member_table_name)} m
    LEFT JOIN {q(item_table_name)} i ON m.Username = i.Owner
    WHERE i."Item ID" IS NULL
      AND m."Login Type" = 'enterprise'
      AND COALESCE(m."# of Groups Owned", 0) = 0
    """
    empty_users = [row[0] for row in con.execute(query).fetchall()]
    
    print(f'Found {len(empty_users)} users with 0 items published.')

    return empty_users


# MAIN FUNCTIONS


def Update_DeleteStatus_Table(entraid_table_name, delete_status_table_name, dry_run=False):
    """This function retrieves the DeleteStatus and Current OrganizationMembers tables from the database. If there is a member in the OrganizationMembers table that is not in the DeleteStatus table, they are added with a DeleteStatus of 0. This function serves to add newly created accounts to the DeleteStatus table so that they can be monitored for deletion if needed."""

    print ("Updating DeleteStatus table with any new users...")

    delete_status_df = read(con, f"SELECT * FROM {q(delete_status_table_name)}")
    entraid_df = read(con, f"SELECT * FROM {q(entraid_table_name)}")

    # Identify new members that are not in the delete status table
    new_users_df = entraid_df[~entraid_df['Username'].isin(delete_status_df['Username'])]
    print(f"Found {len(new_users_df)} new users that are not in the DeleteStatus table.")

    # If there are new users, add them to the delete status table with a status of 0
    if not new_users_df.empty:
        print ("Adding new users to DeleteStatus table with a status of 0...")
        new_delete_status_entries = new_users_df[['Username', 'Name', 'WorkingEmail', 'ManagerEmail']].copy()
        new_delete_status_entries['DeleteStatus'] = 0
        new_delete_status_entries['FlagDate'] = None
        new_delete_status_entries['DeleteDate'] = None
        new_delete_status_entries['Override'] = False
        new_delete_status_entries['updated_date'] = CURRENT_DATE

        # Append the new entries to the existing delete status DataFrame
        updated_delete_status_df = pd.concat([delete_status_df, new_delete_status_entries], ignore_index=True)

        # Upload the updated delete status DataFrame back to the database (not in a dry run)
        if not dry_run:
            write(con, delete_status_table_name, updated_delete_status_df, types=deletestatus_sql_datatypes())
    
    return updated_delete_status_df if not new_users_df.empty else delete_status_df



def person_map(usernames):
    """{account username (lower): the person's NetID}. From HIST_AccountNetIDs (the userPrincipalName the
    Entra lookup matched, latest sighting), else, for a NetID (SSO) account, the NetID in its username.
    ArcGIS-login accounts the lookup has never matched belong to no known person and are left out, unless the
    maintainer has tied them to their owner by hand (account_owners.csv), which wins over the Entra match."""
    suffix = (getenv("AGOL_USERNAME_SUFFIX") or "").lower()
    out = {}
    for u in usernames:
        u = str(u).strip().lower()
        if suffix and u.endswith(suffix) and "@" in u:
            out[u] = u[: -len(suffix)]
    if exists(con, "HIST_AccountNetIDs"):
        for u, netid in con.execute("SELECT Username, NetID FROM HIST_AccountNetIDs ORDER BY LastSeen").fetchall():
            out[u.strip().lower()] = netid.strip().lower()
    return apply_owner_links(out)   # the maintainer's links last: they win (agol_db.account_owner_links)


def Calculate_Delete_Status(delete_status_df, entraid_status_df, empty_users, dry_run=False, run=None):
    """Recalculates every member's DeleteStatus from the latest EntraID lookup and writes it back.

    Rules, applied to every member on every run (2 October 2026 rewrite, register AGOL-024):
      - protected by the maintainer (protected_accounts.csv) -> 0, always
      - Override set                         -> 0
      - another account of the same person is current -> 0. Accounts are tied to a person by the NetID the
        Entra lookup matched (HIST_AccountNetIDs), so an ArcGIS login with any username (a class or project
        account) follows its owner's NetID account (Dan, 20 October 2026).
      - no row in the lookup at all          -> unchanged. Missing data is not evidence of leaving.
      - found in a current-affiliation group -> 0, at ANY earlier status. Before the rewrite only
        status-0 members were checked, so a wrong flag could never clear and a flagged member moved
        to 2 after 30 days whatever Entra said by then.
      - left, owns nothing, NetID login, owns no groups -> 2 at once; FlagDate kept from the first time
        (20 October 2026; until then every empty account went to 2 whatever the person's affiliation)
      - otherwise (not current): 0 -> 1 (flagged); 1 for 30+ days -> 2; else unchanged. A person's flagged
        accounts reach 2 together: only once the most recently flagged of them is 30 days old.

    Every change is written to reports/DeleteStatus_changes_<date>.csv. The run refuses to save if
    it would newly flag more than MAX_NEW_FLAG_FRACTION of the currently unflagged members (default
    0.05), which in practice means the lookup is broken. With dry_run, nothing is saved.
    """

    print ("Calculating delete status for users in DeleteStatus table...")

    # the reviewed list in the private config (current_affiliation_groups.csv, 7 December 2026), else the table
    whitelisted_group_ids = {i for _, i in db_current_groups(con)}

    lookup = {}
    for r in entraid_status_df.itertuples():
        groups = {g.strip().lower() for g in str(r.Groups or "").split(',') if g.strip()} if not pd.isna(r.Groups) else set()
        tried = "" if pd.isna(getattr(r, "EmailsTried", None)) else str(getattr(r, "EmailsTried", "") or "")
        lookup[str(r.Username).strip().lower()] = (r.EntraID_Status, groups, tried)
    empty_users = {str(u).strip().lower() for u in empty_users}

    # Who each account belongs to, and which people are current through any of their accounts.
    person = person_map(delete_status_df['Username'])
    current_people = {person[u] for u, (status, groups, _) in lookup.items()
                      if u in person and status == 1 and groups & whitelisted_group_ids}

    protected = protected_accounts()   # never put up for deletion (the maintainer's list)
    changes, not_identified = [], []
    unflagged_before = max(1, int((delete_status_df['DeleteStatus'] == 0).sum()))

    def set_status(index, row, new_status, reason, flag_date="keep", delete_date="keep"):
        if row.DeleteStatus != new_status:
            changes.append({"Username": row.Username, "From": row.DeleteStatus, "To": new_status, "Reason": reason})
        delete_status_df.at[index, 'DeleteStatus'] = new_status
        if flag_date != "keep":
            delete_status_df.at[index, 'FlagDate'] = flag_date
        if delete_date != "keep":
            delete_status_df.at[index, 'DeleteDate'] = delete_date

    for row in delete_status_df.itertuples():
        username = str(row.Username).strip().lower()
        entra = lookup.get(username)

        if username in protected:
            set_status(row.Index, row, 0, "protected by the maintainer", None, None)

        elif row.Override:
            set_status(row.Index, row, 0, "override", None, None)

        elif person.get(username) in current_people and not (entra and entra[0] == 1 and entra[1] & whitelisted_group_ids):
            set_status(row.Index, row, 0, "current affiliation (another account of the same person)", None, None)

        elif entra is None:
            continue

        # Not identified: not found, but only an address outside the organization could be searched (an ArcGIS login
        # with a gmail address, say) and no NetID or hand link ties the account to a person. Not finding it says
        # nothing about the person, so the account is kept: never flagged, and earlier flags made on that miss are cleared
        # (7 December 2026; Dan, 8 December, 2A: "reset them to kept").
        elif entra[0] == 0 and not searched_as_org(entra[2]) and username not in person:
            not_identified.append(row.Username)
            set_status(row.Index, row, 0, "not identified (only an address outside TAMU could be searched)", None, None)

        elif entra[0] == 1 and entra[1] & whitelisted_group_ids:
            set_status(row.Index, row, 0, "current affiliation", None, None)

        # Empty accounts of people who have left go straight to 2 only when they sign in with a NetID
        # (recreated at the next sign-in) and own no groups (AGOL refuses to delete a group owner). Dan,
        # 20 October 2026: current people's empty accounts are kept; empty ArcGIS-login accounts and group
        # owners take the normal 30-day flag. empty_users holds only accounts meeting both conditions.
        elif username in empty_users:
            first_flag = row.FlagDate if row.DeleteStatus == 2 and not pd.isna(row.FlagDate) else CURRENT_DATE
            set_status(row.Index, row, 2, "owns nothing (left, NetID login, no groups)", first_flag)

        elif row.DeleteStatus == 0:
            set_status(row.Index, row, 1, "not found in Entra" if entra[0] == 0 else "no current-affiliation group",
                       CURRENT_DATE)

        elif row.DeleteStatus == 1 and not pd.isna(row.FlagDate) and (CURRENT_DATE - pd.Timestamp(row.FlagDate).date()).days >= 30:
            set_status(row.Index, row, 2, "flagged 30+ days", delete_date=CURRENT_DATE)

    # A person's flagged accounts reach 2 together: undo a move to 2 while another of their accounts was
    # flagged less than 30 days ago (for example an account flagged for the first time in this run).
    keys = delete_status_df['Username'].astype(str).str.strip().str.lower()
    flagged = delete_status_df[delete_status_df['DeleteStatus'] == 1]
    latest_flag = {}
    for u, flag_date in zip(keys[flagged.index], flagged['FlagDate']):
        if u in person and not pd.isna(flag_date):
            d = pd.Timestamp(flag_date).date()
            latest_flag[person[u]] = max(latest_flag.get(person[u], d), d)
    held = set()
    for index, u in keys.items():
        p = person.get(u)
        if (p in latest_flag and delete_status_df.at[index, 'DeleteStatus'] == 2
                and (CURRENT_DATE - latest_flag[p]).days < 30
                and any(c["Username"] == delete_status_df.at[index, 'Username'] and c["Reason"] == "flagged 30+ days" for c in changes)):
            delete_status_df.at[index, 'DeleteStatus'] = 1
            delete_status_df.at[index, 'DeleteDate'] = None
            held.add(delete_status_df.at[index, 'Username'])
    if held:
        changes[:] = [c for c in changes if not (c["Username"] in held and c["Reason"] == "flagged 30+ days")]
        print(f"Held at 1 until the person's latest flag is 30 days old: {len(held)} accounts")

    if not_identified:
        print(f"Not identified (only an outside address searched, tied to nobody), kept: {len(not_identified)} accounts")

    counts = delete_status_df['DeleteStatus'].value_counts().to_dict()
    moved = pd.DataFrame(changes, columns=["Username", "From", "To", "Reason"])
    print(f"Status now: 0 = {counts.get(0, 0)}, 1 = {counts.get(1, 0)}, 2 = {counts.get(2, 0)}")
    if not moved.empty:
        print("Changes this run:")
        print(moved.groupby(["From", "To", "Reason"]).size().to_string())

    if run is not None:
        changes_path = run.path("DeleteStatus_changes.csv")
        run.note(changes=len(moved), status_counts={str(k): int(v) for k, v in counts.items()},
                 changes_by_reason={f"{f}->{t} {r}": int(n) for (f, t, r), n in moved.groupby(["From", "To", "Reason"]).size().items()} if not moved.empty else {})
    else:
        folder = reports_dir()
        os.makedirs(folder, exist_ok=True)
        changes_path = os.path.join(folder, f"DeleteStatus_changes_{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}{'_dryrun' if dry_run else ''}.csv")
    moved.to_csv(changes_path, index=False)
    print(f"Wrote {len(moved)} changes to {changes_path}")

    max_fraction = float(getenv("MAX_NEW_FLAG_FRACTION") or 0.05)
    newly_flagged = sum(1 for c in changes if c["From"] == 0 and c["To"] == 1)
    over_limit = newly_flagged > max_fraction * unflagged_before
    limit_message = (f"{newly_flagged} of {unflagged_before} unflagged members would be newly flagged, "
                     f"more than {max_fraction:.0%}. Check the EntraID lookup before trusting it.")
    if run is not None:
        run.note(newly_flagged=newly_flagged, unflagged_before=unflagged_before, over_new_flag_limit=over_limit)

    if dry_run:
        # A dry run saves nothing, so it reports the limit instead of stopping, and always finishes.
        if over_limit:
            print("WARNING: a real run would refuse to save: " + limit_message)
        print("Dry run: DeleteStatus table NOT updated.")
        return

    if over_limit:
        raise RuntimeError("Refusing to save: " + limit_message + " Nothing was written.")

    # Upload the updated delete status DataFrame back to the database
    write(con, DELETE_STATUS_TABLE_NAME, delete_status_df, types=deletestatus_sql_datatypes())


def Delete_Users(delete_status_df):
    """This function deletes users that have been marked for deletion for over 30 days."""

    print ("Deleting users that have been marked for deletion for over 30 days...")

    users_to_delete = delete_status_df[delete_status_df['DeleteStatus'] == 2]

    delete_count = 0

    for row in users_to_delete.itertuples():
        print (f"Deleting user {row.Username}")
        delete_count += 1
        # delete_user(row.Username)

    print(f"Deleted {delete_count} users.")


def Archive_DeleteStatus(run_id):
    """Copies the current DeleteStatus table into HIST_DeleteStatus, stamped with today's date, before
    this run replaces it. Until 2 October 2026 every run overwrote the table with no copy kept, so a
    run on a bad lookup could not be undone or even seen afterwards."""
    if not exists(con, DELETE_STATUS_TABLE_NAME):
        return
    if not exists(con, "HIST_DeleteStatus"):
        con.execute(f"CREATE TABLE HIST_DeleteStatus AS SELECT *, CURRENT_DATE AS archived_date, CAST(? AS VARCHAR) AS archived_by_run "
                    f"FROM {q(DELETE_STATUS_TABLE_NAME)}", [run_id])
    else:
        con.execute(f"INSERT INTO HIST_DeleteStatus BY NAME SELECT *, CURRENT_DATE AS archived_date, CAST(? AS VARCHAR) AS archived_by_run "
                    f"FROM {q(DELETE_STATUS_TABLE_NAME)}", [run_id])
    print("Archived the current DeleteStatus table to HIST_DeleteStatus.")


def main(dry_run=False):
    global con
    # A dry run changes nothing but its own line in RUNS.
    with connect() as con, Run(con, 'deletestatus', dry_run=dry_run) as run:
        if not dry_run:
            Archive_DeleteStatus(run.run_id)
        entraid_table_name = collect_entraid_table_name()

        delete_status_df = Update_DeleteStatus_Table(entraid_table_name, DELETE_STATUS_TABLE_NAME, dry_run)
        entraid_status_df = read(con, "SELECT * FROM AGOL_EntraID_Status")

        member_table_name, item_table_name = collect_table_names(con)
        run.note(member_table=member_table_name, item_table=item_table_name, dry_run=dry_run)
        Calculate_Delete_Status(delete_status_df, entraid_status_df, get_empty_users(member_table_name, item_table_name), dry_run, run)
        # Delete_Users(delete_status_df)


# MAIN EXECUTION
###############################################################################################


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description="Recalculate DeleteStatus from the latest EntraID lookup.")
    parser.add_argument("--dry-run", action="store_true", help="report changes without writing to the database")
    main(dry_run=parser.parse_args().dry_run)
