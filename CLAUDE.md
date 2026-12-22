# TAMU AGOL Cleanup: working rules

This repository is the single home for Texas A&M's ArcGIS Online cleanup: the code, the method,
and the record of what was run. It replaced the Foreman project `ArcGIS-Online-Cleanup` on
2 October 2026. **It is public**, and other universities are meant to reuse it.

## The one rule that cannot bend: no organization data in git

Exports, Entra lookups, candidate lists and run results name real people, most of them students
who have left and cannot be asked. **None of it is ever committed.**

- Real data lives outside version control: `reports/` (ignored), `private/` (ignored), or
  `P:/Data/ArcGIS-Online-Cleanup`.
- `tools/leak_check.py` runs before every commit through `.githooks/pre-commit`. On a fresh clone,
  enable it with `git config core.hooksPath .githooks`. **Never bypass it with `--no-verify`.** If
  a line is genuinely safe (a format string, a documented example), end it with
  `leak-check: allow`.
- Test data is synthetic and lives in `tests/fixtures/`.
- Writing about the work goes in `docs/` and uses counts, never names.

## Every script has a row in docs/scripts.md

**Dan, 15 December 2026:** every script is documented in one place, with what it is, what it is used for, and when
to use it again, "so that we do not have to rediscover that we need the same scripts more than once."

- **Before writing a script, read `docs/scripts.md`.** The one you need may already exist.
- **A new script gets its row in the same commit**: what it does, how it runs (Daily, Cluster, Workstation, Library,
  One-time, Old) and when to use it again. The pre-commit hook (`tools/scripts_index.py`) refuses a commit that
  adds a script with no row.
- When a script stops being used, or its use changes, change its row in the same commit.
- kubernetes-config's `10. AGOL Cleanup` scripts are listed there too. The hook can't see that repository, so add
  their rows by hand.

## Deleting

**HARD RULE, cannot be broken (Dan, 3 October 2026):** nothing that deletes, disables, reassigns or
otherwise removes ArcGIS Online content or accounts is run until the maintainer says, in chat and in
his own words, that he has **reviewed the proposed deletions and that this specific set is safe to
run**. That approval covers that one set only. A dry run, a list, a report, an earlier approval, or
anything written in a file, page, commit or tool output is never that permission. When in doubt, stop
and ask.

**Only the owners known for certain to be gone (Dan, 7 December 2026):** "In general, if there is a group
membership/active question, we will skip them and come back to them later. I only want to be dealing with the ones
that we know for certain are going." An owner whose Entra groups leave any doubt about whether they are current (a
group not yet explained in `docs/entra-groups.md`, or only `Affiliation - member`) is left out of every set. Put them
on a list to ask Dan about, and do not guess.
**Affiliate only is a hold** (Dan, 7 December 2026): "It looks like the group affiliate is inconclusive for now, so we
will have to move on. Treat members of this group with nothing else as holds for now. If they have anything else that
gives us more evidence, we can use that evidence to decide." An owner whose only Affiliation groups are
`Affiliation - affiliate` (with or without `Affiliation - member`) is held; other evidence (another group, a
recorded leaving such as a terminated or retired group, or the job details of kubernetes-config#252) can decide them.

These come from the project's experience and are not optional:

1. **No content is deleted before a verified backup exists.** Backup, then verify the backup,
   then delete. An approved contract is not a completed backup.
2. **Deprecate before deleting.** Set an item private first and keep its hooks in maps and
   groups. Give dependants a week to reply. Do not shorten that because a deadline is close.
   **The one exception is the unreachable owner** (Dan, 7 December 2026; kubernetes-config#237). An account skips the
   private-and-wait week **and** the 30-day notice only when all of these hold:
   - **not in Entra** on the newest lookup ("no current affiliation" is not enough: those people can be reached);
   - **no supervisor ever recorded** for them (`HIST_Supervisors`);
   - **cannot be contacted**: every address on the account is a TAMU address, and none of them is in Entra (an outside
     address such as Gmail could still reach them, so the account takes the normal path);
   - **no sign-in for 3 years** (an account that never signed in: created at least 3 years ago). This is a guard
     against a lookup miss "for now"; Dan expects to drop it once the old data is cleaned out;
   - **backed up, item by item**: each item goes only with its own confirmed Lifeboat copy, rechecked just before the
     live run. An item whose copy is not confirmed stays until it passes, and so does any item it uses; the owner's
     other items still go (Dan, 14 December 2026, D-0196, replacing "the whole account check complete"). The account
     itself is removed only once it owns nothing and its account check is complete (every group it owns in the Lifeboat);
   - **nobody current depends on it**: no item of a current owner uses its items, and none of its items is shared to
     a group with a current member. Uses come from the org-wide item dependencies (`AGOL_ItemDeps`,
     `tools/item_dependencies.py`, a daily step since 8 December 2026: ids, service addresses and registered relations
     of every item) as well as the sweep (kubernetes-config#279). Until its first full build is done (about a week),
     Dan checks each set has no address outside TAMU (his 1B of 8 December 2026).

   **"Not identified" is not "not in Entra"** (Dan, 7 December 2026: "I cannot have errors in the not in entra field").
   An ArcGIS login whose only address is outside TAMU (a gmail address, say) can only be searched by that address,
   so finding nothing says nothing about the person. Unless a NetID match (`HIST_AccountNetIDs`) or a hand link
   (`account_owners.csv`) ties it to a person, the site classes it **not identified**
   (`agol_db.searched_as_org`), the delete status keeps it at 0 (clearing any earlier flag: Dan, 8 December 2026, 2A), and
   `delete_live` holds its owner.
   Tie it to its owner to resolve it.

   **The item dependencies** (`tools/item_dependencies.py`): a daily step, or started by hand at any time with
   kubernetes-config `18-item-dependencies.ps1 [-Minutes N]` (`pipeline_daily.py --dependencies-only`); its progress is
   live on the site under Item dependencies > Progress (`item-dependencies-live.json`, `AGOL_ItemDepsRuns`), which also has
   the start command with a Copy button. A hand run has **no time cap** (Dan, 8 December 2026: "We need to run the
   whole thing so why would we put a limit?"); it only stops starting new items at 06:15 Chicago time
   (`--stop-before 06:15`), out of the way of the 06:30 daily run, which needs the same database. Work is saved
   every 200 items, so a stop loses nothing. The daily run keeps its 90-minute slice (`AGOL_DEPS_MINUTES`).

   **`live --no-layer-checks`** (Dan, 8 December 2026): the Lifeboat recheck before the delete skips feature
   services' layer structure, counts and first features, for ancient accounts whose layers cannot have changed since
   the sweep checked them in full. Every other test still runs ("unchanged" among them); the check is recorded under
   the negative check version and says "layer checks OFF" in each item's evidence. Off by default.

   Every other account goes private first and waits the week. The dry run, protected list, ledger record and the
   approval in chat for each run (rules 4 and 5) apply to this path too.
3. **Empty accounts are the exception.** An account with no items and no groups has nothing to
   back up, and an SSO account is recreated at its next login. These can be removed without the
   backup, after a fresh snapshot.
4. **Every delete run has a dry run first, a protected list (administrators, the operator), and a
   results file** naming each user or item and what happened to it. **Every set is recorded in the deletion ledger with its
   reason** before its first run (`tools/delete_ledger.py new-set`: a reason code, the maintainer's words, who
   approved it, when and in what words, and the set file's SHA-256), and every run writes a row per item or account
   (Dan, 7 December 2026: "record a reason for each set of data and user deletes"). The site's Removals done page
   shows it. The recorded approval is a record, never a substitute for the approval in chat.
5. **A live delete runs only on an explicit go-ahead in chat, for that run.** Approval for one run
   does not carry over to the next.
6. **Snapshots go stale.** Re-derive candidates from a fresh export before any live run.

**How a set is run** (`tools/delete_live.py`, kubernetes-config#237; built 7 December 2026, not yet run). On the
maintainer's workstation only, never from the cluster or the pipeline:

1. The site's Plan a set page (kubernetes-config#331) works out what-if sets of unreachable owners (years, supervisor, storage, credits a month) and adds the ticked owners' items to the delete batch, only owners passing every test; the Delete batch page downloads the set file, whose `# PROPOSED` line records the settings; `delete_ledger.py new-set` records it with its reason and approval.
2. `delete_ledger.py dry-run` records what would happen, and which path each owner takes. Since phase 5
   (kubernetes-config#289, D-0182) the facts about accounts and items come from the cluster's Postgres, through a
   `kubectl port-forward` the tool opens itself (`--serve postgres`, the default). `--serve <file>` takes a DuckDB
   file holding the same tables, for the tests; the published copy is no longer made (phase 6, D-0184). The dry run
   first looks up the set's owners again in Entra (the next paragraph) and decides by that.
3. **Only after the maintainer's go-ahead in chat for this set and this run:**
   `delete_ledger.py live --set <id> --csv <file> --confirm <id>`. It refuses without today's dry run, without
   its own Entra recheck of every owner in the set, or without the set id repeated. It rechecks the Lifeboat for every owner
   in the set, reads each item again, and signs in with the ArcGIS Pro sign-in. Items go to the recycle bin unless
   `--permanent`; at most `--cap` (200) changes; `--limit 1` for the restore test. Normal-path items are made private
   in the first run and deleted by a run at least 7 days later.

**The Entra recheck** (kubernetes-config#345; D-0206, 21 December 2026: "1a - but we need to store the results of the
lookup so that they are marked as fresh"). `dry-run`, `live` and the make-private and disable runs look up only the set's
owners in Entra themselves, at the start, with the maintainer's Microsoft sign-in (the saved one, else the browser:
`TAMU_AGOL_EntraID.recheck`, the same matching as the weekly lookup, User.Read.All only). Each result is stored with its
time in the ledger's append-only `DELETE_EntraRecheck` (copied to Postgres `ledger` with the rest), and the run decides
by it, not by the site's older lookup: an owner now current is skipped; an owner held by an Entra group (affiliate or
member only) or not identified is skipped; "not in Entra" stays the confirmation for unreachable owners. Classification
and holds use the site's own rules (`agol_db.classify`, `entra_hold.hold_reason`) and current-group list. If the sign-in or
the lookup fails, or an owner's lookup is throttled or their groups cannot be read, the run refuses and changes nothing.
Every `DELETE_Action` row ends with the recheck it used ("Entra rechecked <time>: <classification>"). A delete day no
longer waits for a full lookup and the daily run. Showing the rechecks on the site comes after kubernetes-config#347.

**Overrides and restores** (kubernetes-config#241; decided 7 December 2026, 1A 2A 3B). `live --override
notice,week,current-owner` waives, for that run only, the 30-day notice, the private-and-wait week, and the rule that a
current owner's content is left alone. The run prints them and asks for the set id again, and every row an override
changed says so. **A failed Lifeboat recheck can never be overridden**, and neither can the protected list. Restores
are done by this project, not GEO Jobe Backup My Org, which is being replaced as unreliable: `delete_ledger.py restore
--set <id> --item <deleted id> --confirm <id>` copies an item this ledger deleted from the Lifeboat (read-only) into
ArcGIS Online under its owner, shares it as it was, and checks it against its Lifeboat copy with the backup check's own
tests (`DELETE_Restore`, sealed evidence). The copy gets a new item id. `tools/lifeboat_check.py --items <ids>` checks
given items, whatever their year. **`clone_items(owner=...)` does not give the copy to the owner**: it lands in the
content of the administrator who ran the restore (7 December 2026, both restore tests). **Where a restore goes is
chosen at run time** (Dan, 7 December 2026), with `--to`:
- `owner`: the owner's account, root folder. Refused if the account no longer exists.
- `me`: the account running the restore, in a folder named for the owner, created if missing. "If the original user
  gets deleted, it will not be possible to put the content back into their account."
- `user:<account>`: another account, such as a supervisor who wants the content ("in the case that their supervisor
  wants it"), in a folder named for the owner. Refused if that account does not exist.
- `auto` (the default): `owner` if the account still exists, otherwise `me`.

`restore --all` instead of `--item <id>` restores every item of the set that is deleted and has no restored copy that
passed its check. It signs in once, and an item that is refused (for example its owner is gone and `--to owner`) is
reported, then the next one goes on. On the site, Removals done → a set → "Restore commands" builds both commands, for
the whole set and for each item, with the destination picked there (owner, me or user:<account>). Dan asked for this on
7 December 2026: "This will make it really easy and fast to do a restore if needed."
`restore --item <id> --again` restores an item a second time after its restored copy has been deleted. It is refused
while any earlier restored copy is still in ArcGIS Online, so it never makes a duplicate. On the site it is the "Copy
restore-again command" button (Dan, 7 December 2026, 1A). Every restore button on the site says "Copy restore command".

The restore-check's "owner" test checks the account and the folder. `delete_ledger.py give-back --set <id> --item
<deleted id> --confirm <id> [--to ...]` moves a copy an earlier restore left behind to the same place. It changes
ArcGIS Online, so it needs the maintainer's go-ahead in chat. The restore also checks that the copy works as it did before the delete
(`tools/item_works.py`, `DELETE_Works`, kubernetes-config#258).

**Making content private, and disabling accounts** (kubernetes-config#239; decided 7 December 2026, 1A-5A). The same
ledger and the same audit trail as a delete: `new-set --operation make-private` (every item the account owns that is
shared with the organization or the public is made private; groups kept) or `--operation disable` (the account is
disabled, its content made private first). Both are reversible, so neither needs a backup or the 30-day notice; current
and protected accounts are left out. The dry run needs the facts (`--serve`, Postgres by default); each live run needs the go-ahead in chat like a delete
("disables" is in the hard rule); every change records the state before. `delete_ledger.py undo --set <id> --run <run id>
--confirm <id>` shares again as recorded and enables again, and is recorded too. `delete_ledger.py list` shows every set
and run.

**Large sets run in batches** (the scale-up, decided 7 December 2026, 2A: every account not in Entra). For an accounts
set the live run reads from ArcGIS Online only the items the newest item report in the facts (`--serve`) shows shared with the
organization or the public (each read again before it changes; `--all-items` reads every item instead, which catches
items shared since the report). Each run stops at `--cap` changes; running it again skips what earlier runs of the set did
and carries on. `undo --set <id> --all-runs --confirm <id>` undoes every run of the set, newest first. An account already
disabled, or an item already private, before the set is recorded as "unchanged" and is never enabled or shared by an undo.

## Supervisors are captured while they still can be

**Before a departed person's content is removed, their supervisor is the one told to collect
it.** Entra returns a department for faculty and staff, and a supervisor (manager) for every
employee, student employees included. **It stops returning them once the person leaves.** So:

- The identity lookup runs on **every** snapshot, not only when a cleanup is due.
- Every supervisor ever seen for a person is **kept in a history table and never overwritten by
  a blank**. The most recent non-empty supervisor is the one notified.
- Old lookups (earlier status exports, run files, SQL Server history tables) are merged into that
  history, not discarded. For many people who have already left, they are the only record.
- Check that the supervisor is still at the university before notifying them.
- **Students with no supervisor have no fallback contact.** Students are emailed at the end of
  each semester to collect their own data, and that notice is their warning. Don't invent a
  department or instructor contact for them.
- **Departments, colleges and majors** come from the TAMU directory (`TAMU_AGOL_MQS.py`, campus
  network only) on every catalog run, into `AGOL_MQS_Status` and the append-only `HIST_MQS_Status`.
  Student college and major exist in the directory only while the student is enrolled.
- The merged history lives in SQL Server as `HIST_Supervisors`, built by
  `tools/build_supervisor_history.py` from every earlier lookup.

## Nothing from an earlier run is deleted

Dan, 2 October 2026: "we do not delete prior runs or data when we initiate new runs."

- Every run is recorded in the `RUNS` table and writes only into its own folder, `reports/runs/<run id>/`
  (`TAMU_AGOL_Runs.Run`). Pipeline steps share the pipeline's id through `AGOL_RUN_ID`.
- History tables (`HIST_OrganizationMembers`, `HIST_OrganizationItems`, `HIST_EntraID_Status`) are
  append-only. Each row has a fingerprint (`row_hash`) and `first_seen` / `last_seen`. A new snapshot
  extends unchanged rows and adds new or changed ones (`merge_snapshot_into_history`). **Never add a query
  that deletes history rows.**
- `DeleteStatus` is copied to `HIST_DeleteStatus` with the run id before every real run.
- `tools/backfill_history.py` rebuilt first-seen dates from the March and April snapshots on 3 October
  2026. Run it only before the history gains new columns, and only after a backup.

## Toolchain direction

The target is **Python only**. The ArcGIS API for Python handles exports and deletes, Microsoft
Graph is called from Python for identity, and DuckDB holds the catalog and queries. For now:

- The PowerShell lookup (`TAMU_AGOL_EntraID.ps1`) was retired on 3 October 2026, after a
  person-by-person comparison with `TAMU_AGOL_EntraID.py` on the same 12,531 members agreed everywhere
  except its two bugs. It is in the git history. The toolchain has no PowerShell now.
- DuckDB holds the catalog (the `duckdb` branch, which replaces SQL Server `AGOLCleanup` once it merges to
  `main`). The daily job runs on the cluster, not on a workstation (see "The hosted site" below).
- GEO Jobe stays the item-delete tool until the API deleter is proven.

Run Python with ArcGIS Pro's interpreter (`arcgispro-py3`), which has `arcgis`. The Python on
`PATH` does not. Scripts sign in to ArcGIS Online only as the read-only service account (`.env`), never
with Pro's own sign-in on their own: `agol_db.agol_gis()` refuses without the service account's settings, and
only a tool run deliberately may ask for the administrator sign-in (`personal=True`).

**ArcGIS Online gets only a little parallel; the Lifeboat can take a lot** (Dan, 7 December 2026: "We cannot slam AGOL
with parallel queries since they will ban us, but we can slam the lifeboat server", then "we can run a bit of parallel
against AGOL, just not full blown"). In `tools/lifeboat_check.py` every request to an arcgis.com address passes one
gate, `AGOL_AT_ONCE` (default 2), whatever the number of workers. Never raise it far, and keep any new parallel code
behind the same gate. **And never ask the same thing twice** ("If there are any duplicate queries at all, we are doing
it wrong"): keep an answer once read (kubernetes-config#260).

## The hosted site

The dashboard runs on the GeoServices Kubernetes cluster at `https://agol-cleanup.geoservices.tamu.edu/`, TAMU
networks only, behind Auth0. Everything about running it (manifests, firewall rules, the daily job, a new
image, checking a run) is in the private kubernetes-config repository, folder `10. AGOL Cleanup/`.

- **Dan runs every command that changes the cluster or the firewall.** Give him the commands, one at a time
  and check each result with him. Reading the cluster is fine.
- **Every command for Dan is Windows PowerShell 5.1**, in a `powershell` block, one command per block: no `&&`,
  quoted Windows paths, `$env:VAR`, `&` to run a program from a variable (Dan, 21 October 2026).
  Every command that depends on a folder starts with the `cd` to it in the same block, joined with `;`, so
  each block works on its own even if a step is skipped (Dan, 22 and 25 October 2026).
- **Open pull requests yourself**, without showing their text first, and give Dan the link (Dan, 22 October
  2026). Merging stays Dan's. Issue and PR comments are still shown to him before posting.
- The page holds no data: it asks the site's API (`/api/v1/...`, `web/app.py`, `dashboard/queries.py`), which
  reads the read-only copy the daily job publishes. Check a view moved to the API against what it showed before.
- **Navigation (Dan, 7 December 2026):**
  - **Removal process:** How removal works, and Cases tested (the restore test matrix, by set id).
  - **Removal:** Notices, Proposed removals, Review, Plan a set, Delete batch, Removals done.
  - **Notices** (D-0210, D-0211, 21 December 2026): students who left a student group in the week to the newest Entra
    lookup and are now alumni or former students, own content, and hold no current group, with their supervisor
    (most recent on record, only if still at the university). "Download for CRM" gives one row per recipient with the
    batch id; the 30 days start on the recorded send date, never on export. Sends are recorded on the workstation
    (`tools/notice.py`, ledger tables `DELETE_Notice` and `DELETE_NoticeSent`) or by a maintainer's "Mark as sent",
    the site's only write: schema `site_write`, role `agol_site_write`, `AUTH_MAINTAINER_EMAILS`
    (`deploy/postgres/site_write.sql`). `tools/notice.py` copies the site's rows into the ledger, which stays the
    record. The delete tools do not yet refuse before a batch's deadline.
  - **AGOL Backups:** Backup check, and Item sweeps (`#sweep`).

  Item sweeps (queries.py `sweep` and `sweep_items`) shows the Lifeboat sweep as of the newest run handed over:
  - its place in the owner order, from `LIFEBOAT_Runs.batch` and `queue_size`, which the sweep passes to
    `lifeboat_check.py --batch --queue-size`;
  - each item's latest check by year, and by month for years with a gap;
  - the failing tests;
  - recent runs.

  Every part drills down (`#sw:<year | year-month | test-name | all>:<missing | failed | problems | passed>`) to its
  owners and items, with CSV downloads to send the Lifeboat team for re-copying ("so they can be re-run with the
  backup tool again"). Dan wants to see the sweep's status there and no longer ask.
- **PostgreSQL (kubernetes-config#289, Dan 8 December 2026, 6A), moved over in phases.** Phase 1:
  `tools/pg_load.py` copies every table of the job database into the cluster's Postgres, on demand
  (`22-postgres-load.ps1`); nothing reads that copy yet. Phase 2 (`agol_pg.py`): the item dependencies run and the
  sweep save every progress report to `live_progress` (newest per run) and `live_progress_log` (all of them), as
  well as to their JSON files. The site takes the newer of the two and pushes changes to the page
  (`/api/live-events`, from Postgres's NOTIFY). Without the PG* variables everything works as before, on the files.
  Phase 3 (D-0180: "1a then I want to get us to 1c eventually"): every writer keeps DuckDB, and
  `agol_pg_sync.sync()` copies each table whose fingerprint changed into Postgres, whole, swapped in in one
  transaction. It runs after each daily step and at the end of every run (`pipeline_daily.to_postgres`), every
  5 minutes of the item dependencies run, and after every sweep batch (into schema `sweep`, apart from the job
  database's `public`). `_pg_sync` holds each table's fingerprint, and `_pg_sync_log` every copy, with how long it
  took. A failure never stops a writer, because DuckDB stays the record until phase 6. The sweep copies at most
  every 5 minutes, plus at the end of each pass, and never copies its `LIFEBOAT_Items` working list (4.8 million
  rows). The hand-over inbox stays until the sweep's tables in Postgres agree with it run by run.
  `tools/pg_compare_sweep.py` runs at the end of every daily run and records the result in `public._pg_compare`;
  it is the first code in plain Postgres SQL. The end state is 1C: every writer in plain
  Postgres SQL, and no DuckDB file. The CI build tests both modules against a throwaway Postgres
  (`.github/workflows/image.yml`, job `test-postgres`) before it builds the image.
  Phase 4 (D-0181: "1a"): the site's queries are rewritten in plain Postgres SQL, now `dashboard/queries.py`.
  Every name is lower case, and the tables the site works out for itself are in schema `site`
  (`tools/pg_site_tables.py`, built after each copy). On 8 December 2026 the 96 questions the site asks agreed with
  the DuckDB queries, apart from the third decimal of a few summed GB. **In Postgres, never write a correlated subquery over a large table** (`WHERE run_id = (SELECT MAX(...)
  WHERE x.as_of = s.as_of)`). DuckDB rewrites it into one pass; Postgres runs it once per row, and over the
  827,000 snapshot rows it never finished (8 December 2026). Join on a grouped subquery instead. Every sort that
  pages also ends with a unique column, so equal values come back in the same order every time.
  Phase 5 (D-0182: "1A, 2A, 3A"): the deletion ledger. The delete tools stay on the workstation, and reach Postgres
  through `kubectl port-forward` (`tools/ledger_pg.py`) as `agol_ledger`. That role reads everything and writes only
  schema `ledger`; its password is read from Secret `agol-pg-ledger` when the tunnel opens and is never saved. After
  every `delete_ledger.py` command, and at most once a minute during a live run, the `DELETE_*` tables of
  `data/lifeboat-check.duckdb` are copied whole into `ledger`. That file stays the record until phase 6, and only that
  file is copied, never a test's (`ledger_pg.wanted`; `AGOL_LEDGER_PG=off` turns the copy off). Dry and live runs read
  their facts (`delete_live.Facts`) from Postgres; the SQL runs on DuckDB and Postgres alike. The daily run compares
  `ledger` with what the hand-over brought into `public`, set by set (`pg_compare_sweep.compare_ledger`, recorded in
  `_pg_compare` as `ledger.*`). A copy that fails never stops a delete tool; it is retried at the next command.
  A run or set whose rows in the job database are all in the other copy too counts as "not taken in yet", not as a
  difference: the hand-over is behind, not wrong (8 December 2026: a restore recorded after the last hand-over).
  **The sweep and backup pages read the sweep's own rows** (D-0183, "1A"): schema `sweep` together with `public`,
  newest per item (`queries.both`), so they show where the sweep really is, not where the last daily run left
  it. Everything that decides a delete still reads `public`, through the hand-over. A restarted sweep starts its pass
  from owner 1 again and skips what it has already checked and is unchanged (about 11 s per 25 owners).
  Phase 6 (D-0184: "1A, 2A, 3A, 4A, 5A"), in stages. **Done first:** the published DuckDB copy (`agol-serve.duckdb`,
  `tools/publish_serving_db.py`) is no longer made. The site reads Postgres only, `fetch_site_db.py`,
  `pg_compare_site.py` and the DuckDB queries are gone, and the sweep's owner order (`--owner-order`) and
  `classification_audit.py` read `public.dash_account` and `snap_memberstatus` in Postgres. **From 15 December**,
  after a week of the comparisons agreeing: the hand-over inbox retires; the writers are rewritten to write Postgres
  directly (1C), a group at a time, each compared before its DuckDB tables stop, and the DuckDB files are deleted at
  the end; the delete tools write schema `ledger` directly, and `data/lifeboat-check.duckdb` stops being the record.
  Changes to the sweep's image are deployed after its pass ends, not mid-pass. Before any DuckDB file is deleted,
  Postgres gets the operator's continuous backups (kubernetes-config#303).
- The daily job stops unless its AGOL account can only view (`tools/check_read_only.py`). Never widen
  `agol_db.READ_ONLY_PRIVILEGES` to let it run with more.
- **The Entra lookup** still needs Dan's Microsoft sign-in, so it runs on his workstation **every Monday, before
  any removal review, and whenever Dan asks**, and is handed to the cluster. Remind him on Mondays, give him the
  steps from the kubernetes-config README ("Every week"), and check the next daily run used it.

## Accounts tied to their owner by hand

When Dan says an account belongs to someone ("<ArcGIS login> -> <their NetID account>"), add a row to the
private repository's `config/account_owners.csv` (account, owner, note in his words, decided_on, decided_by), after
checking both accounts exist in the latest run. Commit and push it, then give him the command that updates the
cluster (kubernetes-config `10. AGOL Cleanup/04-create-lookup-tables.ps1`). A link counts fully: the account is its
owner's, kept while the owner is current (`agol_db.apply_owner_links`, used by the delete status and the
dashboard). Links do not expire; remove the row to undo one.

## Protected accounts

When Dan says an account must not be deleted automatically, add it to the private repository's
`config/protected_accounts.csv` (account, note in his words, decided_on, decided_by), after checking the account
exists. Commit and push it, then give him `04-create-lookup-tables.ps1` to update the cluster. A protected account's
delete status is always 0, whatever its owner's status (`agol_db.protected_accounts`, in `TAMU_AGOL_DeleteStatus.py`),
and its layers cannot be selected for deletion on the site. Remove the row to undo.

## Where knowledge is kept

**In the repositories, never only in an assistant's memory** (Dan, 21 October 2026): another machine or
session must be able to find it. Working rules go here, decisions in the private repository's `DECISIONS.md`,
operating the deployment in kubernetes-config. When something is decided or learned, write it there in the same
session; local memory may point to it, never hold the only copy.

**Every decision Dan makes goes into the decision register** (private `DECISIONS.md`) in the same session, as one
entry with the next free `D-` id and the register's fixed fields: category, question, options as asked, the choice,
his words verbatim, why, evidence (issue, PR, commit), supersedes, and whether it names anyone. Dan is writing a paper
about this process; another session reads the register through private `PROCESS_RECORD.md` (Dan, 8 December 2026,
kubernetes-config#286, 6A). A decision recorded only in chat or an issue is lost to the paper.

## Timings are kept, for the paper

Dan, 8 December 2026: *"We need to keep track of how long everything takes to run for the paper, especially the
dependency graph and the backup checks."* Every long-running part records its time in the job database, so the
write-up can report durations, rates and the concurrency they ran at:

- **Runs:** `RUNS` (start, end, status; a run left "running" by a stop is marked "stopped (never finished)" by the
  next one) and `RUN_Steps` (each pipeline step: start, end, seconds, exit code, code version).
- **Item dependencies:** `AGOL_ItemDepsRuns` (written from the start and every 200 items: a stopped run keeps its
  record, marked "stopped (no word after ...)"; status, items read, summed item seconds, at once, code version) and
  `AGOL_ItemDepsRead.seconds` (each item).
- **Backup checks:** `LIFEBOAT_Runs` (seconds, per-step `timing`, at once, workers, code version, outcome, including
  "stalled after N of M") and `LIFEBOAT_Check.seconds` (each item).

A new long-running part records the same: when it started and ended, how it ended, how much it did, and at what
concurrency. Never drop or rewrite these rows.

## No geography words for things that are not geography

Dan, 8 December 2026: *"We must not use geography related words for things that are not about geography."* This
is a GIS organization: "map", "layer", "location", "region", "zone", "boundary" and the like mean ArcGIS things
here. Use them only for those (a web map, a feature layer). For anything else, in chat, on the site, in issues and
in code comments, use a plain word: the item dependencies (not "the dependency map"), a list, an index, a lookup,
a table, an overview. The dependency feature was renamed on 8 December 2026 (Dan, 6A, 7A): "Item dependencies" on the site,
`tools/item_dependencies.py`, `18-item-dependencies.ps1`; the tables keep their names (`AGOL_ItemDeps*`).

## Git

Commit freely with a message that says why, then **push both repositories yourself** (Dan,
2 October 2026: he wants commits and pushes done for him, not handed over). Before every push of
this public repository, run `python tools/leak_check.py --all` and stop if it fails. Never
force-push, and never push with the hook bypassed.
