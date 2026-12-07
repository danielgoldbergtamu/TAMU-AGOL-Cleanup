# What the Entra Affiliation groups mean

The Entra lookup records every group a person is in. The `Affiliation - ...` groups say what the person is to the
university, and the cleanup decides from them whether an owner is **current** (kept) and whether they **can be
contacted** (given the 30-day notice). This page records what each group means, as the maintainer has explained it.
Group names only; no people. The reviewed list of current groups is `config/current_affiliation_groups.csv` in the
private repository.

The pattern is `Affiliation - <kind>[:<role>[:<state>]][@<system member>]`.

## How a person leaves (the maintainer, 7 December 2026)

A student who separates without graduating becomes a **former student** (`affiliate:formerstudent@...`); one who
graduates becomes an **alumnus** (`affiliate:alumni@...`). Both keep a working email. Some months later they leave both
and are **only an affiliate** (`Affiliation - affiliate`, usually with `Affiliation - member`): **an affiliate only
cannot be contacted**. Eventually they leave Entra altogether.

## Groups explained by the maintainer

| Group | Meaning | Current | Can be contacted |
|---|---|---|---|
| `affiliate:formerstudent@...` | left without graduating, for some months | no | yes |
| `affiliate:alumni@...` | graduated, for some months | no | yes |
| `Affiliation - affiliate` (alone, or with `Affiliation - member`) | after former student or alumni ends; **inconclusive**: such owners are held, unless other evidence decides them (7 December 2026) | held | **no** |
| `employee:faculty:retired@...`, `employee:staff:retired@...` | retired | faculty: yes (decided 1B); staff: no | yes, they keep their email (7 December 2026) |
| `employee:...:terminated@...` (staff, non-compensated, any campus) | employment or appointment ended | no | **no**, their email ends (7 December 2026) |
| `member:instructor:current@gv.tamu.edu` | an instructor at Galveston | **yes** | yes | <!-- group names, not people: leak-check: allow -->
| `employee:graduateassistant:active@tees.edu` | a TEES graduate research assistant | **yes** | yes | <!-- group names, not people: leak-check: allow -->
| `employee:studentworker:active@al-rsch.edu` | a student worker for AgriLife Research | **yes** | yes | <!-- group names, not people: leak-check: allow -->
| `employee:nca:active@tamus.edu` | an active non-compensated appointment | **yes** (decided 1A) | yes | <!-- group names, not people: leak-check: allow -->

The last four were missing from the reviewed list for campuses other than the main one (kubernetes-config#249).

## Current by name, at every campus (the maintainer, 7 December 2026)

> employee:*:active, member:instructor:current/future and student:enrolled are all groups that should be considered active.

So besides the reviewed list, every group named like one of these counts as current, at any campus or agency
(`CURRENT_GROUP_PATTERNS` in `agol_db.py`, used by `current_groups()`):

- `Affiliation - employee:<role>:active@<any>` (faculty, staff, student worker, graduate assistant, non-compensated, ...)
- `Affiliation - member:instructor:current@<any>` and `...:future@<any>`
- `Affiliation - student:enrolled:<any>@<any>` (current and future terms)

`affiliate:*` groups never count by name, even when they say "active" (for example `affiliate:compass-usa:active`).
On the lookup of 7 December 2026 the patterns added 59 groups to the reviewed 14, and moved 22 accounts from "no
current affiliation" to current.
