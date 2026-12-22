# Every script, what it is for, and when to use it again

Dan, 15 December 2026: "I want to make sure that every script we write is documented in a location so we know what
they are all, what they are used for, and when we should use them again so that we do not have to rediscover that we
need the same scripts more than once."

**The rule:** a new script gets its row here in the same commit. The pre-commit hook (`tools/scripts_index.py`)
refuses a commit if a script in this repository has no row. Before writing a new script, look here first: the one
you need may already exist.

How to read **Runs**:
- **Daily**: a step of the cluster's 06:30 run (`pipeline_daily.py`). Nobody starts it by hand.
- **Cluster**: runs on the cluster on its own schedule.
- **Workstation**: Dan runs it on his workstation when the "When to use it" column says so.
- **Library**: imported by other scripts, never run on its own.
- **One-time**: did its job once. Kept to show how it was done; run it again only for the reason given.
- **Old**: from before the move to the cluster (22 October 2026), not in any run since. Check before using it.

Python on the workstation is the ArcGIS Pro clone:
`& "$env:LOCALAPPDATA\ESRI\conda\envs\arcgispro-py3-clone-1\python.exe" <script>`, from
`C:\TAMU\TAMU-AGOL-Cleanup-duckdb`.

## The daily run

| Script | What it does | Runs | When to use it again |
|---|---|---|---|
| `pipeline_daily.py` | The daily run: refreshes everything from ArcGIS Online (read-only) and rebuilds the site's data; the group inventory weekly. | Daily | Every day at 06:30. Start one by hand with kubernetes-config's `12-first-run.ps1`, or only the site's data with `pipeline_daily.py --dashboards-only` (`14-rebuild-dashboards.ps1`). |
| `tools/check_read_only.py` | The daily run's first step. It stops the run unless the service account can only view. | Daily | Automatic. Run it by hand after anyone changes the service account's role. |
| `TAMU_AGOL_Catalog.py` | Downloads the ArcGIS Online reports, loads them, and adds the old ones to the history tables. | Daily | Automatic. |
| `TAMU_AGOL_DeleteStatus.py` | Works out each member's delete status (flagged, then due 30 days later). | Daily | Automatic, always `--dry-run` (nothing saved, nothing sent). |
| `tools/group_inventory.py` | Lists the organization's groups and the items shared to each. About 13 minutes. | Daily (weekly) | Automatic, once a week: a daily run reuses the newest inventory while it is under `AGOL_GROUPS_EVERY_DAYS` (7) days old (D-0207). Take one now with `pipeline_daily.py --groups` or `AGOL_GROUPS_FORCE=1`. |
| `tools/removal_summary.py` | Counts and lists what could be removed once the backup is complete. | Daily | Automatic. |
| `tools/item_dependencies.py` | Finds what every item uses, by id and by service address (`AGOL_ItemDeps`). | Daily | Automatic (new and changed items only). For a full read now, use kubernetes-config's `18-item-dependencies.ps1`. |
| `tools/credits.py` | Records the credit balance, each account's use per day and service, and Esri's credit reports. | Daily | Automatic. Holds the figures for credit reports (FINDINGS 15 Dec 2026; kubernetes-config#341). |
| `dashboard/build_dashboard_data.py` | Builds the site's data from the database. | Daily | Automatic. |
| `dashboard/build_full_dashboard.py` | Builds the site's full page. | Daily | Automatic. |

## The Lifeboat backup

| Script | What it does | Runs | When to use it again |
|---|---|---|---|
| `tools/lifeboat_sweep.py` | Checks every item against its Lifeboat copy, year by year, without stopping. | Cluster | Runs on its own (kubernetes-config `17-...`). Rerun after the Lifeboat is restored or re-copied (D-0195). |
| `tools/lifeboat_check.py` | Checks that given items are in the Lifeboat, complete and usable. | Workstation | Before a delete, to confirm particular items: `--items <ids>`. |
| `tools/lifeboat_export.py` | Packs the workstation's Lifeboat check results into one file for the cluster. | Workstation | Through kubernetes-config's `16-send-lifeboat-check.ps1`, after a workstation Lifeboat check. |
| `tools/pg_compare_sweep.py` | Compares the sweep's own results in Postgres with what the hand-over delivered. | One-time | Only to decide again whether the hand-over inbox can be retired (#289 phase 3). |

## Deleting and restoring (only on Dan's go-ahead in chat; CLAUDE.md, "Deleting")

| Script | What it does | Runs | When to use it again |
|---|---|---|---|
| `tools/delete_ledger.py` | The deletion ledger: `new-set` records a set and its reason, then `dry-run`, `live` and `restore`. `dry-run` and `live` look up the set's owners again in Entra first (Dan's Microsoft sign-in) and store the results (kubernetes-config#345). | Workstation | For every removal set. `live` only after Dan's go-ahead for that set and that run. |
| `tools/delete_live.py` | The live delete step that `delete_ledger.py live` runs. | Library | Never on its own. |
| `tools/delete_restore.py` | Restores a deleted item from the Lifeboat and checks it. | Library | Through `delete_ledger.py restore --set <id> --item <id> --confirm <id>`. |
| `tools/notice.py` | The 30-day notice for students who have just left (D-0210, D-0211): who is due, the CRM file (`export`, to reports/notices), recording a file downloaded from the site's Notices page (`record --csv`), the send date and deadline (`sent --batch <id> --on <day>`), and copying the site's "Mark as sent" records into the ledger (`pull`). Writes only the ledger (`DELETE_Notice`, `DELETE_NoticeSent`). | Workstation | After each Monday Entra lookup, for that week's graduates; and after each send from the CRM. `list` shows every batch and its deadline. |
| `tools/item_works.py` | Records whether an item works now: the before picture for a delete, and the comparison after a restore. | Library | Run by the delete and restore steps. |
| `tools/ledger_pg.py` | Copies the ledger and the delete facts to and from the cluster's Postgres. | Library | Used by the delete tools (needs the port-forward). |
| `TAMU_AGOL_DeleteUsers.py` | Lists the accounts at delete status 2 into `UsersToDelete.csv`. It removes nothing. | Old | Superseded by `delete_ledger.py new-set`. |

## People: Entra and the directory

| Script | What it does | Runs | When to use it again |
|---|---|---|---|
| `tools/fetch_member_report.py` | Downloads the newest member report to a CSV, as the read-only account. | Workstation | Step 1 of the weekly Entra lookup (kubernetes-config's `15-entra-lookup.ps1` runs it). |
| `TAMU_AGOL_EntraID.py` | Looks up every member in Entra: affiliation, department, supervisor, groups. Needs Dan's browser sign-in. | Workstation | Every Monday, before any removal review, and on request. Through `15-entra-lookup.ps1`. A delete day no longer needs it: the delete tools look up the set's owners themselves with its `recheck()` (kubernetes-config#345). |
| `TAMU_AGOL_MQS.py` | Looks members up in the TAMU directory (MQS): department, classification, major, supervisor. | Workstation | When department reporting needs it. Needs the MQS credentials (`tools/set-mqs-credentials.ps1`). |
| `tools/set-mqs-credentials.ps1` | Stores the MQS client id and secret in `.env`. | Workstation | Once per machine, or when the MQS secret changes. |
| `tools/classification_audit.py` | Finds members in Entra who may be wrongly called not current. | Workstation | After the current-groups list changes, or when someone is reported misclassified (#232). |
| `tools/entra_group_names.py` | Names the Entra groups the classification audit counts. | Workstation | With `classification_audit.py --group-names`. |
| `tools/build_supervisor_history.py` | Merges every supervisor lookup ever made into one history. | One-time | Only if the supervisor history has to be rebuilt from old lookups. |
| `tools/name_lookup.py` | Filled in the names of supervisors and members from before 20 October 2026. | One-time | Only if names from before that date have to be filled again. |

## The database

| Script | What it does | Runs | When to use it again |
|---|---|---|---|
| `agol_db.py` | The job database (DuckDB), the read-only ArcGIS sign-in and the file locations. | Library | Never on its own. |
| `TAMU_AGOL_Runs.py` | Run tracking and the append-only history, shared by every step. | Library | Never on its own. |
| `agol_pg.py` | Live progress of the long runs, kept in Postgres. | Library | Never on its own. |
| `agol_pg_sync.py` | Copies the tables a step changed into Postgres. | Library | Automatic after each step. |
| `tools/pg_load.py` | Copies every table into Postgres, changed or not. | Workstation | Through kubernetes-config's `22-postgres-load.ps1`, when Postgres has to be reloaded whole. |
| `tools/pg_site_tables.py` | Builds the tables the site derives from the job's tables. | Library | Automatic. |
| `tools/migrate_to_duckdb.py` | Copied the SQL Server database into DuckDB and proved the copy matched (20 October 2026). | One-time | Only for another move from SQL Server. |
| `tools/backfill_history.py` | Rebuilt first-seen dates in the history tables from older snapshots (3 October 2026). | One-time | Only if history rows are lost again. |

## The site

| Script | What it does | Runs | When to use it again |
|---|---|---|---|
| `web/app.py` | The site, agol-cleanup.geoservices.tamu.edu (Auth0 sign-in). | Cluster | Always running (kubernetes-config `09-web.deployment.yaml`). |
| `dashboard/queries.py` | The site's queries (Plan a set, Credits, and the rest). | Library | Never on its own. |
| `dashboard/entra_hold.py` | Decides which owners their Entra groups hold back from removal. | Library | Never on its own. |
| `tools/dependency_types.py` | The item types the item dependencies read. | Library | Never on its own. |
| `tools/removal_diagram.py` | Draws the removal workflow for the site. | Workstation | Whenever `docs/removal-criteria.md` changes. Change both together. |

## Repository upkeep

| Script | What it does | Runs | When to use it again |
|---|---|---|---|
| `tools/leak_check.py` | Refuses a commit that would publish organization data. | Every commit | Automatic (pre-commit hook). |
| `tools/scripts_index.py` | Refuses a commit if a script has no row in this file. | Every commit | Automatic (pre-commit hook). |

## Old, from before the cluster

| Script | What it does | Runs | When to use it again |
|---|---|---|---|
| `TAMU_AGOL_Main.py` | The old run that called Catalog, DeleteStatus, DeleteUsers and UserQuotas in turn. | Old | Superseded by `pipeline_daily.py`. |
| `tools/weekly-run.ps1` | The old weekly workstation run: lookups, catalog, delete-status dry run, snapshot. | Old | Superseded by the daily run and `15-entra-lookup.ps1`. |
| `TAMU_AGOL_UserQuotas.py` | Found members over the storage quota and emailed them. | Old | Not in any run. The storage emails need a fresh decision first. |
| `emails/TAMU_AGOL_EmailUsers.py` | Emailed members flagged or due for deletion, and those over quota (spring 2026). | Old | Not in any run. Any email to owners needs Dan's decision first. |

## kubernetes-config, `10. AGOL Cleanup` (Dan runs these, from that folder)

These live in the other repository; their own comment help says more. They are listed here so there is one place to
look.

| Script | What it does | When to use it again |
|---|---|---|
| `03-create-secrets.ps1` | Creates the app's Secrets from the workstation's `.env`. | When a password or key changes. |
| `04-create-lookup-tables.ps1` | Creates the ConfigMap of reviewed lookup tables (colleges, protected accounts, current groups...). | After any of those private tables change. |
| `07-seed-database.ps1` | Put the first DuckDB database on the cluster's disk. | One-time. Only to start the cluster over. |
| `12-first-run.ps1` | Starts a daily run now and follows it. | When a run should not wait for 06:30 (for example, after a new Entra lookup that the site should show at once). |
| `13-send-entra-lookup.ps1` | Hands a workstation Entra lookup to the cluster. | Run by `15-entra-lookup.ps1`. On its own only to resend a lookup. |
| `14-rebuild-dashboards.ps1` | Rebuilds only the site's data, in minutes. | After a new image changes how the site is built; `-Part Handover` to take in a Lifeboat hand-over now. |
| `15-entra-lookup.ps1` | The weekly Entra lookup in one go: member report, lookup, hand-over. | Every Monday, and before a removal review. A delete day does not need it (kubernetes-config#345). |
| `16-send-lifeboat-check.ps1` | Hands workstation Lifeboat check results to the cluster. | After a workstation Lifeboat check. |
| `18-item-dependencies.ps1` | Starts the item dependencies read now. | When the dependencies should not wait for 06:30. |
| `19-postgres-operator.ps1` | Installs the PostgreSQL operator. | One-time. Only on a new cluster or an operator upgrade. |
| `20-postgres-secrets.ps1` | Creates the Postgres passwords. | One-time. Only to rotate them. |
| `22-postgres-load.ps1` | Loads every table into Postgres (`tools/pg_load.py`). | When Postgres has to be reloaded whole. |
| `23-postgres-ledger.ps1` | Lets the ledger role create its own schema. | One-time. Only on a new database. |
| `watch-run.ps1` | Follows a run until it ends, without being cut off. | To follow a run again, or the newest one. |
