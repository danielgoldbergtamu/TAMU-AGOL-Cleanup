# When an item may be removed from ArcGIS Online

The maintainer's checklist, so the rules do not have to be remembered (asked for 7 December 2026). It gathers
rules decided between October and December 2026; where each one came from is in brackets. The details of the backup
check are in [backup-check-plan.md](backup-check-plan.md), and the delete rules in [`../CLAUDE.md`](../CLAUDE.md),
"Deleting".

An item is a **candidate for removal** only when **every** line below holds. Being a candidate deletes nothing: the
maintainer reviews a specific set and approves it in writing, and only that set is run (the hard rule, 3 October
2026).

## 1. The person has left Texas A&M

- **The owner is no longer affiliated**: not in Entra, or in Entra with no current-affiliation group (cleanup
  status "not in Entra" or "no current affiliation"), on a fresh Entra lookup.

  **How a person leaves Entra** (the maintainer, 7 December 2026). A student who separates without graduating moves
  to former student (`Affiliation - affiliate:formerstudent@...`); one who graduates moves to alumni
  (`Affiliation - affiliate:alumni@...`). Both still have a working email. Some months later they leave both groups
  and are only an affiliate (`Affiliation - affiliate`, usually with `Affiliation - member`), and **an affiliate only
  cannot be contacted**. Eventually they are removed from Entra altogether. So "no current affiliation" covers both
  people who can still be emailed (former students, alumni) and people who cannot (affiliates only).
- **The owner has been told, and the notice period is over**: delete status 1 (flagged, owner and supervisor
  emailed) for at least 30 days, then status 2. The supervisor notified is the most recent one ever recorded for
  the person (`HIST_Supervisors`; a blank never overwrites one). Students with no supervisor get no fallback
  contact (2 October 2026).
  **An owner no longer in Entra cannot be given the notice** (the maintainer, 14 December 2026): leaving Entra closes
  the TAMU mailbox, and most accounts carry only TAMU addresses. Such owners take the unreachable-owner path
  (section 4) when they meet its tests.
- **The account is not protected**: not an administrator, the operator, or on the protected list
  (`protected_accounts.csv` in the private repository), and has no override.
- **An ArcGIS login (not a NetID) counts as its owner's**: it is kept while its recorded owner is current
  (`account_owners.csv`).

## 2. Nobody current still uses the item

- **Nobody current can use it** (8 November 2026): it is not shared with the organization or the public, and no
  group it is shared with has a current member. A course group's instructor counts like anyone else.
- **Nothing kept depends on it**: every map, app, view, survey or site that uses it is itself a candidate, or is
  backed up and points at the Lifeboat copy.
- Warnings shown for the maintainer to weigh, not automatic: public layers that may be embedded elsewhere, recent
  edits to the data by other people, field and mobile use (Survey123, Field Maps, offline areas, sync), delete
  protection, authoritative or deprecated status, organization settings that point at the item.
- **Not used**: last viewed and view counts (bots read almost every layer daily); research or records checks
  (users were told not to keep research data in ArcGIS Online).

## 3. A complete backup is in the Lifeboat, and can be recovered

The Lifeboat (the on-premises ArcGIS Enterprise portal) holds a copy that passes **every** test of the latest
check (`tools/lifeboat_check.py`):

- **the item itself**: matched by its original item id, same type, same layers, tables and fields, same feature
  and attachment counts (or file size), and not changed in ArcGIS Online since the copy was made;
- **its owner**: the owner's account exists in the Lifeboat and owns the copy; or, when the owner has no Lifeboat
  account, the copy is held under the default account the backup gave such items ("owner substituted": the backup
  team, 7 December 2026; accepted by the maintainer, 3A). The real owner is the ArcGIS Online one, recorded by the
  check and shown on the site beside the item;
- **its sharing, groups and their users**: the same sharing level, every group it is shared with exists in the
  Lifeboat with its owner, and the copy is shared with each. The groups' members are recorded from ArcGIS Online, so
  they can be put back after a restore; a member without a Lifeboat account is a note, not a failure (7 December
  2026: nobody uses the Lifeboat itself);
- **what it depends on**: every item it uses is in the Lifeboat, and the copy points at those copies, never back
  at ArcGIS Online: a copy that points at ArcGIS Online means the backup did not work properly (the maintainer,
  7 December 2026);
- **what depends on it**: every item in ArcGIS Online that uses it is checked too (and kept or a candidate);
- **usable**: the copy answers a query and its first features read the same.

And, around the check:

- **its creation year is on the reviewed list of restored years** (`lifeboat_restored_years.csv`, private
  repository); a year counts as restored only when the maintainer says so (8 November 2026);
- **a failed check keeps the item** until a later check passes (the six pilot failures, 9 November 2026);
- **a recovery has been proven**: the Lifeboat is a read-only store; nothing is used from it, and anything needed
  is restored to ArcGIS Online and used there. So before the first set is deleted, one item **of each kind** (a hosted
  layer with a view, a web map that uses it, an app or dashboard, and a file item) is deleted, restored from the
  Lifeboat to ArcGIS Online, and checked by the maintainer to work there with its dependencies (8 November 2026; each
  kind, 7 December 2026). Each restored year is also sampled the same way (below).

## 4. How it is run

- Candidates are re-derived from a fresh export before any live run; snapshots go stale.
- **Every approved item is checked again right before the delete run**, and any that no longer passes is dropped
  from the run (7 December 2026): a new share, a group's members changing or a new map using it do not change the
  item's modified date, so the sweep may not have seen them.
- Deprecate first: the item is made private and kept in its maps and groups for a week. Except for an **unreachable owner** (not in Entra, no
  supervisor ever recorded, only TAMU addresses, no sign-in for 3 years, fully backed up, nobody current depending on
  it): their content skips the week and the 30-day notice (CLAUDE.md, "Deleting", rule 2; kubernetes-config#237).
- Every delete run has a dry run first and a results file naming every item and what happened to it.
- After a delete, the next run confirms the item is gone from ArcGIS Online and still in the Lifeboat.
- **Every set has a reason in the deletion ledger** (`tools/delete_ledger.py`; 7 December 2026), and the site's
  Removals done page shows, for everything that has left ArcGIS Online and has a Lifeboat copy, when it went and why
  ("removed outside the cleanup" when the ledger has no set for it).

## 5. Leaving the Lifeboat

- A removed item or account **may leave the Lifeboat 180 days after it left ArcGIS Online** (the maintainer,
  7 December 2026). The site lists what has reached that date; it removes nothing.
- Removing anything from the Lifeboat is a set of its own in the deletion ledger, with its reason and the
  maintainer's written approval, like any delete.
- Only what is in the Lifeboat counts: once the backup has covered every year, it is the project's one snapshot, and
  data never in it is not tracked (7 December 2026).

**The one exception**: an account with no items and no groups has nothing to back up and can be removed without
the Lifeboat check, after a fresh snapshot (section 1 still applies).

The same rules as a diagram, for discussing with the team: [removal-workflow.svg](removal-workflow.svg) (also the site's
"How removal works" page; drawn by `tools/removal_diagram.py`, so change it there with this file).
