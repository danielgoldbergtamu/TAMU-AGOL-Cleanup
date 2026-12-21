# File Name: TAMU_AGOL_EntraID.py
# Description: Looks up every ArcGIS Online member in Microsoft Entra ID (through Microsoft Graph)
#              and writes their affiliation status, department, supervisor and group memberships.
#              Python replacement for TAMU_AGOL_EntraID.ps1, with the same input and output.
# Date: 2026-10-02
#
# Why it replaces the PowerShell version: that script downloaded every account in the tenant
# (about 150,000, two to three hours) on each run in order to match about 12,500 members. This one
# asks Graph only about the members, 20 lookups per $batch request.
#
# Output columns are identical to the PowerShell version (reports/AGOL_EntraID_Status.csv), so
# TAMU_AGOL_Catalog.py and TAMU_AGOL_DeleteStatus.py read it unchanged:
#   Username, Email, Name, EmailsTried, EntraID_Status, ManagerEmail, ManagerDepartment,
#   UserDepartment, WorkingEmail, Groups, updated_date
#
# Two deliberate differences. Groups are written in full: the PowerShell version cut them at 1,000
# characters, which in the 30 July output cut 743 rows and could drop the affiliation group that
# marks someone as current. And an alias (otherMails) lookup is made only for members who did not
# match on userPrincipalName or mail. The PowerShell version also appended alias matches to
# EmailsTried for members who had already matched; that one leaves status, department, supervisor and
# groups unaffected.
#
# Every run also adds the supervisors it sees to the HIST_Supervisors table, because Entra stops
# returning a supervisor once someone leaves (see CLAUDE.md), and the first and last names of the members
# and supervisors it finds to HIST_PersonNames, for the same reason (20 October 2026), and each account's
# NetID (its Entra userPrincipalName) to HIST_AccountNetIDs, so that every account of one person, ArcGIS
# logins with any username included, can be assessed together. Turn all three off with --no-history.
# Since 7 December 2026 it also writes each group's name (kind=group in the .people.csv), recorded in
# HIST_EntraGroupNames, so the site can show every member's groups by name (kubernetes-config#234), and each
# account's job details (title, employee type, company, office, department, account enabled; kind=detail) to
# HIST_EntraUserDetails (kubernetes-config#252).
#
# Configuration (.env beside this file):
#   ENTRA_TENANT          tenant id or primary domain
#   ENTRA_CLIENT_ID       a public-client app allowed delegated User.Read.All
#   ORG_EMAIL_DOMAIN      domain that NetID-style usernames belong to
#   AGOL_USERNAME_SUFFIX  suffix AGOL adds to SSO usernames, e.g. _tamu
#   AGOL_DUCKDB           the DuckDB file (default data/agol.duckdb) for the history tables
#
# Usage (from the cloned ArcGIS Pro environment):
#   python TAMU_AGOL_EntraID.py --input_csv_path reports/OrganizationMembers_2026_10_01.csv
#   python TAMU_AGOL_EntraID.py --input_csv_path ... --limit 25 --output_csv_path reports/entra_test.csv

import argparse
import base64
import csv
import ctypes
import hashlib
import http.server
import json
import os
import re
import secrets
import sys
import threading
import time
import urllib.parse
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import requests
from dotenv import load_dotenv

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
GRAPH = "https://graph.microsoft.com/v1.0"
# User.Read.All: what Connect-MgGraph -Scopes User.Read.All asks for. GroupMember.Read.All (7 December 2026,
# kubernetes-config#234): the names of the groups each member is in, not only their ids
SCOPES = ("https://graph.microsoft.com/User.Read.All https://graph.microsoft.com/GroupMember.Read.All offline_access")
BATCH_SIZE = 20                       # Graph's limit per $batch request
# The job details kept for every member found (the maintainer, 7 December 2026, kubernetes-config#252): the title
# ("Retired" shows someone has left), the kind of employee, the company, the office, the department, and whether the
# Entra account is enabled. Each value is kept with the lookups that first and last saw it (HIST_EntraUserDetails),
# blanks included, so a title that goes blank is seen too. User.Read.All covers all of them.
DETAIL_FIELDS = ("jobTitle", "employeeType", "companyName", "officeLocation", "department", "accountEnabled")
USER_FIELDS = "id,userPrincipalName,mail,displayName,givenName,surname," + ",".join(DETAIL_FIELDS)
OUTPUT_COLUMNS = ["Username", "Email", "Name", "EmailsTried", "EntraID_Status", "ManagerEmail",
                  "ManagerDepartment", "UserDepartment", "WorkingEmail", "Groups", "updated_date"]


# Sign-in: authorization code with PKCE and a localhost redirect, the same browser flow
# Connect-MgGraph uses. The sign-in is reused between runs (7 December 2026): the refresh token is saved,
# encrypted with Windows DPAPI for this Windows user only, under %LOCALAPPDATA%\TAMU-AGOL-Cleanup (never in the
# repository), and the next run tries it before opening a browser. A run that needs a permission the saved sign-in
# does not have (tools/entra_group_names.py asks for GroupMember.Read.All) falls back to the browser. --sign-in on
# each script forces a new browser sign-in, e.g. as another account. Off Windows nothing is saved.
###########################################################################################

class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data, protect):
    """Encrypt (protect) or decrypt bytes with Windows DPAPI for the current user; None off Windows or on failure."""
    if os.name != "nt":
        return None
    buf = ctypes.create_string_buffer(data, len(data))
    src, out = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), _Blob()
    fn = ctypes.windll.crypt32.CryptProtectData if protect else ctypes.windll.crypt32.CryptUnprotectData
    if not fn(ctypes.byref(src), None, None, None, None, 0x1, ctypes.byref(out)):   # 0x1: no UI
        return None
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(out.pbData)


def token_cache_path(client_id):
    base = os.getenv("LOCALAPPDATA") or os.path.expanduser("~")
    return os.path.join(base, "TAMU-AGOL-Cleanup", f"entra-signin-{client_id[:8]}.bin")



class GraphAuth:
    def __init__(self, tenant, client_id):
        self.authority = f"https://login.microsoftonline.com/{tenant}/oauth2/v2.0"
        self.client_id = client_id
        self.access_token = None
        self.refresh_token = None
        self.expires_at = 0
        self.lock = threading.Lock()
        self.cache = token_cache_path(client_id)

    def _load(self):
        try:
            saved = json.loads(_dpapi(open(self.cache, "rb").read(), False) or b"{}")
        except (OSError, ValueError):
            return None
        return saved if saved.get("authority") == self.authority and saved.get("refresh_token") else None

    def _save(self):
        blob = _dpapi(json.dumps({"authority": self.authority, "refresh_token": self.refresh_token,
                                  "saved_at": time.strftime("%Y-%m-%d %H:%M")}).encode(), True)
        if not blob:
            return
        try:
            os.makedirs(os.path.dirname(self.cache), exist_ok=True)
            with open(self.cache + ".tmp", "wb") as fh:
                fh.write(blob)
            os.replace(self.cache + ".tmp", self.cache)
        except OSError:
            pass   # not saved: the next run signs in in the browser

    def sign_in(self, fresh=False):
        """Reuse the saved sign-in if it still works and allows SCOPES; otherwise sign in in the browser."""
        saved = None if fresh else self._load()
        if saved:
            try:
                self._token({"grant_type": "refresh_token", "refresh_token": saved["refresh_token"]})
                print(f"Reusing the Entra sign-in saved {saved.get('saved_at', '')} (--sign-in to sign in again).", flush=True)
                return
            except RuntimeError as e:
                print(f"The saved Entra sign-in cannot be used ({str(e)[:120]}); signing in in the browser.", flush=True)
        self._browser_sign_in()

    def _browser_sign_in(self):
        verifier = secrets.token_urlsafe(64)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        state = secrets.token_urlsafe(16)
        received = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                received.update(urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query))
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                self.end_headers()
                self.wfile.write(b"Signed in. You can close this tab and return to the lookup.")

            def log_message(self, *args):
                pass

        server = http.server.HTTPServer(("localhost", 0), Handler)
        redirect_uri = f"http://localhost:{server.server_port}"
        url = f"{self.authority}/authorize?" + urllib.parse.urlencode({
            "client_id": self.client_id, "response_type": "code", "redirect_uri": redirect_uri,
            "scope": SCOPES, "state": state, "code_challenge": challenge,
            "code_challenge_method": "S256", "prompt": "select_account"})
        print("Opening a browser for Microsoft sign-in (waiting up to 15 minutes). If nothing opens, visit:\n" + url,
              flush=True)
        webbrowser.open(url)
        # Keep answering requests until the sign-in result arrives: a browser may send a favicon or
        # pre-connect request first, and a single handle_request() would give up on that.
        deadline = time.time() + 900
        server.timeout = 30
        while "code" not in received and "error" not in received and time.time() < deadline:
            server.handle_request()
        server.server_close()
        if "code" not in received and "error" not in received:
            raise RuntimeError("Sign-in was not completed within 15 minutes.")

        if received.get("state", [""])[0] != state or "code" not in received:
            raise RuntimeError(f"Sign-in failed: {received.get('error_description', received.get('error', ['no code returned']))[0]}")
        self._token({"grant_type": "authorization_code", "code": received["code"][0],
                     "redirect_uri": redirect_uri, "code_verifier": verifier})

    def _token(self, form):
        form = {**form, "client_id": self.client_id, "scope": SCOPES}
        response = requests.post(f"{self.authority}/token", data=form, timeout=60)
        if response.status_code != 200:
            raise RuntimeError(f"Token request failed: {response.json().get('error_description', response.text)[:300]}")
        body = response.json()
        self.access_token = body["access_token"]
        self.refresh_token = body.get("refresh_token", self.refresh_token)
        self.expires_at = time.time() + int(body.get("expires_in", 3600))
        if self.refresh_token:
            self._save()

    def header(self):
        with self.lock:
            if time.time() > self.expires_at - 300:
                self._token({"grant_type": "refresh_token", "refresh_token": self.refresh_token})
            return {"Authorization": f"Bearer {self.access_token}"}


# Graph calls, 20 at a time, retrying throttled requests
###########################################################################################

def run_batch(auth, requests_by_id, attempts=6):
    """POST up to 20 sub-requests to $batch. Returns {id: (status, body)}; retries 429/5xx."""
    pending = dict(requests_by_id)
    results = {}
    for attempt in range(attempts):
        if not pending:
            break
        payload = {"requests": [{"id": rid, "method": "GET", "url": spec["url"], "headers": spec.get("headers", {})}
                                for rid, spec in pending.items()]}
        response = requests.post(f"{GRAPH}/$batch", json=payload, headers=auth.header(), timeout=120)
        if response.status_code in (429, 503, 504):
            time.sleep(int(response.headers.get("Retry-After", 2 ** attempt)))
            continue
        response.raise_for_status()
        wait = 0
        for sub in response.json()["responses"]:
            if sub["status"] in (429, 503, 504) and attempt < attempts - 1:
                wait = max(wait, int(sub.get("headers", {}).get("Retry-After", 2 ** attempt)))
                continue
            results[sub["id"]] = (sub["status"], sub.get("body") or {})
            pending.pop(sub["id"], None)
        if pending:
            time.sleep(wait or 2 ** attempt)
    for rid in pending:
        results[rid] = (429, {})
    return results


def run_all(auth, specs, workers, label):
    """Run {id: spec} through $batch in chunks of 20, several chunks at a time."""
    ids = list(specs)
    chunks = [ids[i:i + BATCH_SIZE] for i in range(0, len(ids), BATCH_SIZE)]
    results, done = {}, 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for chunk_result in pool.map(lambda c: run_batch(auth, {i: specs[i] for i in c}), chunks):
            results.update(chunk_result)
            done += 1
            if done % 25 == 0 or done == len(chunks):
                print(f"  {label}: {done}/{len(chunks)} batches")
    return results


def get_all_pages(auth, first_url, body):
    """Follow @odata.nextLink outside $batch, for the rare member of more than 999 groups."""
    values = list(body.get("value", []))
    link = body.get("@odata.nextLink")
    while link:
        response = requests.get(link, headers=auth.header(), timeout=120)
        response.raise_for_status()
        page = response.json()
        values += page.get("value", [])
        link = page.get("@odata.nextLink")
    return values


# Matching members to accounts, exactly as the PowerShell version did
###########################################################################################

def format_email(value, domain, suffix):
    """netid@example.edu from 'netid@example.edu_org' or 'netid' (Format-Email in the .ps1)."""
    value = (value or "").strip()
    if suffix and value.endswith(suffix):
        value = value[: -len(suffix)]
    if "@" in value:
        value = value.split("@")[0]
    return f"{value}@{domain}" if value else ""


def emails_to_try(row, domain, suffix):
    """Addresses that identify this account's person. A NetID (SSO) account: its email and its NetID. An
    ArcGIS-login account: only the email on the account, plus the NetID when that email is at the org domain
    or at its "email." subdomain (the old student address). Never the username of an ArcGIS login, and never
    the local part of any other address: an ArcGIS username that happens to look like a NetID, or a gmail
    address's local part, is a different person's NetID as often as not (20 October 2026; until then both
    were tried, as in the PowerShell version, and 167 ArcGIS logins matched an address that was only a guess)."""
    username = (row.get("Username") or "").strip().lower()
    email = (row.get("Email") or "").strip()
    local, _, mail_domain = email.lower().rpartition("@")
    candidates = [email]
    if suffix and username.endswith(suffix.lower()) and "@" in username:
        candidates.append(format_email(username, domain, suffix))
    if local and mail_domain in (domain.lower(), "email." + domain.lower()):
        candidates.append(f"{local}@{domain}")
    seen, out = set(), []
    for value in candidates:
        value = (value or "").strip()
        if value and value.lower() not in seen:
            seen.add(value.lower())
            out.append(value)
    return out


def odata_list(values):
    return ",".join("'" + v.replace("'", "''") + "'" for v in values)


def users_url(filter_text):
    return f"/users?$select={USER_FIELDS}&$filter=" + urllib.parse.quote(filter_text, safe="(),'=$:/")


def pick_match(candidates, users):
    """First candidate email that equals a user's userPrincipalName or mail wins."""
    for email in candidates:
        key = email.lower()
        for user in users:
            if key in ((user.get("userPrincipalName") or "").lower(), (user.get("mail") or "").lower()):
                return user, email
    return None, ""


# Supervisor history (CLAUDE.md: capture supervisors every run, never overwrite with a blank)
###########################################################################################

def member_key(username, suffix):
    """netid@example.edu_org -> netid@example.edu: the key HIST_Supervisors and HIST_PersonNames use."""
    user = (username or "").strip().lower()
    return user[: -len(suffix)] if suffix and user.endswith(suffix.lower()) else user


# The history writers below open the database only for their own write (agol_db, DuckDB: one writer at a time);
# the catalog does not hold it while this lookup runs. Each is an upsert in one pass: matching rows get their dates
# widened, new ones are added, and nothing is overwritten with a blank.

def record_names(people, run_date, source):
    """Adds first and last names to HIST_PersonNames, one row per email and name; a changed name is a new
    row, and nothing is overwritten with a blank. people: iterable of (email, first, last, display)."""
    import pandas as pd
    from agol_db import connect

    rows = {}
    for email, first, last, display in people:
        email = (email or "").strip().lower()
        first, last, display = (first or "").strip() or None, (last or "").strip() or None, (display or "").strip()
        if email and (first or last or display):
            rows[(email, first or "", last or "")] = (email, first, last, display)
    frame = pd.DataFrame(list(rows.values()), columns=["Email", "FirstName", "LastName", "DisplayName"])
    frame["seen"], frame["source"] = run_date, source
    with connect() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS HIST_PersonNames (Email VARCHAR NOT NULL, FirstName VARCHAR, LastName VARCHAR,
                       DisplayName VARCHAR, FirstSeen DATE NOT NULL, LastSeen DATE NOT NULL, Sources VARCHAR NOT NULL)""")
        con.register("src", frame)
        match = ("t.Email = s.Email AND COALESCE(t.FirstName, '') = COALESCE(s.FirstName, '') "
                 "AND COALESCE(t.LastName, '') = COALESCE(s.LastName, '')")
        con.execute(f"""UPDATE HIST_PersonNames t SET
                LastSeen = GREATEST(t.LastSeen, CAST(s.seen AS DATE)), FirstSeen = LEAST(t.FirstSeen, CAST(s.seen AS DATE)),
                DisplayName = COALESCE(NULLIF(s.DisplayName, ''), t.DisplayName),
                Sources = CASE WHEN contains(t.Sources, s.source) THEN t.Sources ELSE t.Sources || ';' || s.source END
            FROM src s WHERE {match}""")
        con.execute(f"""INSERT INTO HIST_PersonNames
            SELECT s.Email, s.FirstName, s.LastName, NULLIF(s.DisplayName, ''), CAST(s.seen AS DATE), CAST(s.seen AS DATE), s.source
            FROM src s WHERE NOT EXISTS (SELECT 1 FROM HIST_PersonNames t WHERE {match})""")
        con.unregister("src")
    print(f"Name history: {len(frame)} names recorded in HIST_PersonNames.")


def record_group_names(groups, run_date):
    """Adds Entra group names to HIST_EntraGroupNames, one row per group id and name, with the dates it was seen; a
    renamed group gets a new row and keeps the old one (kubernetes-config#234). groups: iterable of (id, name)."""
    import pandas as pd
    from agol_db import connect

    rows = {((g or "").strip().lower(), (n or "").strip()) for g, n in groups if (g or "").strip() and (n or "").strip()}
    if not rows:
        print("Group names: none in this lookup (made without GroupMember.Read.All?).")
        return
    frame = pd.DataFrame(sorted(rows), columns=["GroupId", "Name"])
    frame["seen"] = run_date
    with connect() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS HIST_EntraGroupNames (GroupId VARCHAR NOT NULL, Name VARCHAR NOT NULL,
                       FirstSeen DATE NOT NULL, LastSeen DATE NOT NULL)""")
        con.register("src", frame)
        con.execute("""UPDATE HIST_EntraGroupNames t SET LastSeen = GREATEST(t.LastSeen, CAST(s.seen AS DATE)),
                       FirstSeen = LEAST(t.FirstSeen, CAST(s.seen AS DATE)) FROM src s WHERE t.GroupId = s.GroupId AND t.Name = s.Name""")
        con.execute("""INSERT INTO HIST_EntraGroupNames SELECT s.GroupId, s.Name, CAST(s.seen AS DATE), CAST(s.seen AS DATE)
                       FROM src s WHERE NOT EXISTS (SELECT 1 FROM HIST_EntraGroupNames t WHERE t.GroupId = s.GroupId AND t.Name = s.Name)""")
        con.unregister("src")
    print(f"Group names: {len(frame)} recorded in HIST_EntraGroupNames.")


def record_netids(pairs, run_date):
    """Adds (AGOL username, NetID) pairs to HIST_AccountNetIDs; the NetID is the Entra userPrincipalName the
    account matched, whatever address matched it. One row per pair, with the dates it was seen."""
    import pandas as pd
    from agol_db import connect

    frame = pd.DataFrame(sorted({(u.strip().lower(), n.strip().lower()) for u, n in pairs}), columns=["Username", "NetID"])
    frame["seen"] = run_date
    with connect() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS HIST_AccountNetIDs (Username VARCHAR NOT NULL, NetID VARCHAR NOT NULL,
                       FirstSeen DATE NOT NULL, LastSeen DATE NOT NULL)""")
        con.register("src", frame)
        con.execute("""UPDATE HIST_AccountNetIDs t SET LastSeen = GREATEST(t.LastSeen, CAST(s.seen AS DATE)),
                              FirstSeen = LEAST(t.FirstSeen, CAST(s.seen AS DATE))
                       FROM src s WHERE t.Username = s.Username AND t.NetID = s.NetID""")
        con.execute("""INSERT INTO HIST_AccountNetIDs SELECT s.Username, s.NetID, CAST(s.seen AS DATE), CAST(s.seen AS DATE) FROM src s
                       WHERE NOT EXISTS (SELECT 1 FROM HIST_AccountNetIDs t WHERE t.Username = s.Username AND t.NetID = s.NetID)""")
        con.unregister("src")
    print(f"Account NetIDs: {len(frame)} recorded in HIST_AccountNetIDs.")


def detail_value(user, field):
    """A job detail as text: '' when Entra has none, 'true'/'false' for accountEnabled."""
    v = user.get(field)
    return "" if v is None else ("true" if v else "false") if isinstance(v, bool) else str(v).strip()


def record_details(details, run_date):
    """Adds (AGOL username, field, value) to HIST_EntraUserDetails: one row per value an account has had, with the
    lookups that first and last saw it (kubernetes-config#252). Re-recording the same lookup adds no rows."""
    import pandas as pd
    from agol_db import connect

    frame = pd.DataFrame(sorted({(u.strip().lower(), f, v) for u, f, v in details}), columns=["Username", "Field", "Value"])
    frame["seen"] = run_date
    with connect() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS HIST_EntraUserDetails (Username VARCHAR NOT NULL, Field VARCHAR NOT NULL,
                       Value VARCHAR NOT NULL, FirstSeen DATE NOT NULL, LastSeen DATE NOT NULL)""")
        if len(frame):
            con.register("src", frame)
            con.execute("""UPDATE HIST_EntraUserDetails t SET LastSeen = GREATEST(t.LastSeen, CAST(s.seen AS DATE)),
                                  FirstSeen = LEAST(t.FirstSeen, CAST(s.seen AS DATE))
                           FROM src s WHERE t.Username = s.Username AND t.Field = s.Field AND t.Value = s.Value""")
            con.execute("""INSERT INTO HIST_EntraUserDetails SELECT s.Username, s.Field, s.Value, CAST(s.seen AS DATE), CAST(s.seen AS DATE)
                           FROM src s WHERE NOT EXISTS (SELECT 1 FROM HIST_EntraUserDetails t
                                                        WHERE t.Username = s.Username AND t.Field = s.Field AND t.Value = s.Value)""")
            con.unregister("src")
    print(f"Job details: {len(frame)} values recorded in HIST_EntraUserDetails.")


def record_supervisors(rows, run_date):
    import pandas as pd
    from agol_db import connect

    suffix = os.getenv("AGOL_USERNAME_SUFFIX", "")
    seen = {}
    for row in rows:
        if not row["ManagerEmail"]:
            continue
        key = (member_key(row["Username"], suffix), row["ManagerEmail"].strip().lower())
        sightings = seen.get(key, (None, None, 0))[2] + 1
        seen[key] = (row["ManagerDepartment"] or None, row["UserDepartment"] or None, sightings)
    frame = pd.DataFrame([(u, m, md, ud, n) for (u, m), (md, ud, n) in seen.items()],
                         columns=["UserEmail", "ManagerEmail", "ManagerDepartment", "UserDepartment", "Sightings"])
    frame["seen"] = run_date
    with connect() as con:
        con.register("src", frame)
        con.execute("""UPDATE HIST_Supervisors t SET
                LastSeen = CASE WHEN t.LastSeen IS NULL OR t.LastSeen < CAST(s.seen AS DATE) THEN CAST(s.seen AS DATE) ELSE t.LastSeen END,
                FirstSeen = CASE WHEN t.FirstSeen IS NULL OR t.FirstSeen > CAST(s.seen AS DATE) THEN CAST(s.seen AS DATE) ELSE t.FirstSeen END,
                ManagerDepartment = COALESCE(NULLIF(s.ManagerDepartment, ''), t.ManagerDepartment),
                UserDepartment = COALESCE(NULLIF(s.UserDepartment, ''), t.UserDepartment),
                Sightings = t.Sightings + s.Sightings,
                Sources = CASE WHEN contains(t.Sources, 'TAMU_AGOL_EntraID.py') THEN t.Sources ELSE t.Sources || ';TAMU_AGOL_EntraID.py' END
            FROM src s WHERE t.UserEmail = s.UserEmail AND t.ManagerEmail = s.ManagerEmail""")
        con.execute("""INSERT INTO HIST_Supervisors (UserEmail, ManagerEmail, ManagerDepartment, UserDepartment, FirstSeen, LastSeen, Sightings, Sources)
            SELECT s.UserEmail, s.ManagerEmail, NULLIF(s.ManagerDepartment, ''), NULLIF(s.UserDepartment, ''),
                   CAST(s.seen AS DATE), CAST(s.seen AS DATE), s.Sightings, 'TAMU_AGOL_EntraID.py'
            FROM src s WHERE NOT EXISTS (SELECT 1 FROM HIST_Supervisors t WHERE t.UserEmail = s.UserEmail AND t.ManagerEmail = s.ManagerEmail)""")
        con.unregister("src")
    print(f"Supervisor history: {int(frame['Sightings'].sum()) if len(frame) else 0} supervisor sightings recorded in HIST_Supervisors.")


def people_file(lookup_csv_path):
    return os.path.splitext(lookup_csv_path)[0] + ".people.csv"


def record_history_from_files(lookup_csv_path, run_date=None):
    """Records supervisors, names and NetIDs from a lookup file and its .people.csv. Used by this script after a
    lookup, and by the daily job for a lookup made elsewhere. Re-recording the same files adds no rows."""
    run_date = run_date or date.fromtimestamp(os.path.getmtime(lookup_csv_path))
    with open(lookup_csv_path, encoding="utf-8-sig", newline="") as fh:
        rows = [{k: (v or "") for k, v in r.items()} for r in csv.DictReader(fh)]
    names, netids, groups, details = [], [], [], []
    if os.path.exists(people_file(lookup_csv_path)):
        with open(people_file(lookup_csv_path), encoding="utf-8", newline="") as fh:
            for r in csv.DictReader(fh):
                if r["kind"] == "name":
                    names.append((r["key"], r["first"], r["last"], r["display"]))
                elif r["kind"] == "netid":
                    netids.append((r["key"], r["first"]))
                elif r["kind"] == "group":   # an Entra group's id and name (kubernetes-config#234)
                    groups.append((r["key"], r["first"]))
                elif r["kind"] == "detail":  # an account's job detail: field, value (kubernetes-config#252)
                    details.append((r["key"], r["first"], r["last"]))
    record_supervisors(rows, run_date)
    record_names(names, run_date, "TAMU_AGOL_EntraID.py")
    record_netids(netids, run_date)
    record_group_names(groups, run_date)
    if details:   # a lookup made before 7 December 2026 has none
        record_details(details, run_date)


# Main
###########################################################################################

def lookup(auth, members, domain, suffix, workers=4):
    """Looks up these members in Entra (signed in already: auth). members: dicts with Username, Email and Name, as in the
    member report. Returns {"rows": one OUTPUT_COLUMNS dict per member, in order; "errors": usernames throttled;
    "unread": usernames found whose groups could not be read;
    "names", "netids", "group_names" ({id: name}), "details": what main writes beside the lookup}. The whole lookup
    (main) and the delete tools' recheck of a set's owners (tools/delete_live.py, kubernetes-config#345, D-0206) both
    use it, so both match and read members the same way."""
    # 1. Match on userPrincipalName or mail.
    tried = {i: emails_to_try(m, domain, suffix) for i, m in enumerate(members)}
    specs = {str(i): {"url": users_url(f"userPrincipalName in ({odata_list(e)}) or mail in ({odata_list(e)})")}
             for i, e in tried.items() if e}
    found = {}
    for rid, (status, body) in run_all(auth, specs, workers, "primary match").items():
        if status == 200:
            user, used = pick_match(tried[int(rid)], body.get("value", []))
            if user:
                found[int(rid)] = (user, used)

    # 2. Members still unmatched: look for their addresses among account aliases (otherMails).
    alias_specs = {}
    for i, emails in tried.items():
        if i not in found and emails:
            clause = " or ".join(f"otherMails/any(o:o eq {odata_list([e])})" for e in emails)
            alias_specs[str(i)] = {"url": users_url(clause) + "&$count=true", "headers": {"ConsistencyLevel": "eventual"}}
    for rid, (status, body) in run_all(auth, alias_specs, workers, "alias match").items():
        users = body.get("value", []) if status == 200 else []
        if users and users[0].get("userPrincipalName"):
            upn = users[0]["userPrincipalName"]
            tried[int(rid)].append(upn)
            found[int(rid)] = (users[0], upn)

    # 2b. Still unmatched: look among every address on the mailbox (proxyAddresses), e.g. an old
    #     email.tamu.edu or departmental address on an ArcGIS-login account (20 October 2026).
    proxy_specs = {}
    for i, emails in tried.items():
        if i not in found and emails:
            clause = " or ".join(f"proxyAddresses/any(p:p eq {odata_list(['smtp:' + e])})" for e in emails)
            proxy_specs[str(i)] = {"url": users_url(clause) + "&$count=true", "headers": {"ConsistencyLevel": "eventual"}}
    proxy_failed = 0
    for rid, (status, body) in run_all(auth, proxy_specs, workers, "proxy address match").items():
        proxy_failed += status != 200
        users = body.get("value", []) if status == 200 else []
        if users and users[0].get("userPrincipalName"):
            upn = users[0]["userPrincipalName"]
            tried[int(rid)].append(upn)
            found[int(rid)] = (users[0], upn)
    if proxy_failed:
        print(f"  proxy address match: {proxy_failed} requests failed (those members stay unmatched)")

    # 3. Supervisor and groups for every matched account.
    ids = {user["id"] for user, _ in found.values()}
    manager_specs = {f"m{uid}": {"url": f"/users/{uid}/manager?$select=mail,department,displayName,givenName,surname"} for uid in ids}
    group_specs = {f"g{uid}": {"url": f"/users/{uid}/memberOf?$select=id,displayName&$top=999"} for uid in ids}
    extra = run_all(auth, {**manager_specs, **group_specs}, workers, "supervisors and groups")

    run_date = date.today()
    rows, errors, names, netids, group_names, details, unread = [], [], [], [], {}, [], []
    for i, member in enumerate(members):
        emails = tried[i]
        row = {"Username": member.get("Username", ""), "Email": member.get("Email", ""), "Name": member.get("Name", ""),
               "EmailsTried": ", ".join(emails)[:500], "EntraID_Status": 0, "ManagerEmail": "",
               "ManagerDepartment": "", "UserDepartment": "", "WorkingEmail": "", "Groups": "",
               "updated_date": run_date.isoformat()}
        if i in found:
            user, used = found[i]
            m_status, m_body = extra.get(f"m{user['id']}", (404, {}))
            g_status, g_body = extra.get(f"g{user['id']}", (404, {}))
            if m_status in (429,) or g_status in (429,):
                errors.append(row["Username"])
            if g_status != 200:   # groups not read: the member's affiliation is unknown, not "none"
                unread.append(row["Username"])
            groups = get_all_pages(auth, None, g_body) if g_status == 200 else []
            group_names.update({g["id"]: g["displayName"] for g in groups if g.get("id") and g.get("displayName")})
            row.update({
                "EntraID_Status": 1,
                "UserDepartment": user.get("department") or "",
                "WorkingEmail": used,
                "ManagerEmail": (m_body.get("mail") or "") if m_status == 200 else "",
                "ManagerDepartment": (m_body.get("department") or "") if m_status == 200 else "",
                "Groups": ", ".join(g["id"] for g in groups),   # never cut: a dropped affiliation group reads as "departed"
            })
            names.append((member_key(row["Username"], suffix), user.get("givenName"), user.get("surname"), user.get("displayName")))
            details += [(row["Username"], f, detail_value(user, f)) for f in DETAIL_FIELDS]
            if user.get("userPrincipalName"):
                netids.append((row["Username"], user["userPrincipalName"]))
            if m_status == 200 and m_body.get("mail"):
                names.append((m_body["mail"], m_body.get("givenName"), m_body.get("surname"), m_body.get("displayName")))
        rows.append(row)

    return {"rows": rows, "errors": errors, "unread": unread, "names": names, "netids": netids, "group_names": group_names,
            "details": details}


def recheck(members, fresh=False, group_names=False, workers=4):
    """Signs in (a saved sign-in if it still works, else the browser) and looks up only these members: the delete tools'
    recheck of a set's owners (kubernetes-config#345, D-0206). Reads the same .env as main. group_names=False asks only
    for User.Read.All, as the weekly lookup does (--no-group-names): the groups' names come from the site's tables.
    Returns lookup()'s result."""
    load_dotenv(os.path.join(SCRIPT_DIR, ".env"), override=True)
    tenant, client_id = os.getenv("ENTRA_TENANT"), os.getenv("ENTRA_CLIENT_ID")
    domain, suffix = os.getenv("ORG_EMAIL_DOMAIN"), os.getenv("AGOL_USERNAME_SUFFIX", "")
    missing = [n for n, v in (("ENTRA_TENANT", tenant), ("ENTRA_CLIENT_ID", client_id), ("ORG_EMAIL_DOMAIN", domain)) if not v]
    if missing:
        raise RuntimeError(f"missing in .env: {', '.join(missing)}")
    global SCOPES
    if not group_names:
        SCOPES = "https://graph.microsoft.com/User.Read.All offline_access"
    auth = GraphAuth(tenant, client_id)
    auth.sign_in(fresh=fresh)
    return lookup(auth, members, domain, suffix, workers)


def main():
    load_dotenv(os.path.join(SCRIPT_DIR, ".env"), override=True)
    parser = argparse.ArgumentParser(description="Look up AGOL members in Entra ID.")
    parser.add_argument("--input_csv_path", required=True, help="AGOL member report (Username, Email, Name)")
    parser.add_argument("--output_csv_path", default=os.path.join(SCRIPT_DIR, "reports", f"AGOL_EntraID_Status_{time.strftime('%Y%m%d-%H%M%S')}.csv"),
                        help="defaults to a new timestamped file, so a standalone run never overwrites an earlier one")
    parser.add_argument("--limit", type=int, default=0, help="only the first N members (for testing)")
    parser.add_argument("--workers", type=int, default=4, help="batches in flight at once")
    parser.add_argument("--no-history", action="store_true", help="do not update HIST_Supervisors")
    parser.add_argument("--sign-in", action="store_true", help="sign in in the browser even if a saved sign-in works")
    # 10 December 2026: the sign-in asked for an administrator's approval of GroupMember.Read.All, approved on 7 December.
    # Without it, memberOf still gives each group's id (as before 7 December), so the statuses are unchanged; only the
    # group names are missing, and the names already recorded stay in HIST_EntraGroupNames
    parser.add_argument("--no-group-names", action="store_true",
                        help="sign in with User.Read.All only: group ids but not their names (no GroupMember.Read.All)")
    args = parser.parse_args()

    tenant, client_id = os.getenv("ENTRA_TENANT"), os.getenv("ENTRA_CLIENT_ID")
    domain, suffix = os.getenv("ORG_EMAIL_DOMAIN"), os.getenv("AGOL_USERNAME_SUFFIX", "")
    missing = [n for n, v in (("ENTRA_TENANT", tenant), ("ENTRA_CLIENT_ID", client_id), ("ORG_EMAIL_DOMAIN", domain)) if not v]
    if missing:
        sys.exit(f"Missing in .env: {', '.join(missing)}")

    with open(args.input_csv_path, encoding="utf-8-sig", newline="") as fh:
        members = [r for r in csv.DictReader(fh) if (r.get("Username") or "").strip()]
    if args.limit:
        members = members[: args.limit]
    print(f"{len(members)} members to look up.")

    auth = GraphAuth(tenant, client_id)
    if args.no_group_names:
        global SCOPES
        SCOPES = "https://graph.microsoft.com/User.Read.All offline_access"
        print("Without group names (--no-group-names): User.Read.All only.", flush=True)
    auth.sign_in(fresh=args.sign_in)
    started = time.time()

    run_date = date.today()
    found = lookup(auth, members, domain, suffix, args.workers)
    rows, errors, names, netids, group_names, details = (found[k] for k in ("rows", "errors", "names", "netids", "group_names", "details"))

    os.makedirs(os.path.dirname(os.path.abspath(args.output_csv_path)), exist_ok=True)
    with open(args.output_csv_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=OUTPUT_COLUMNS, quoting=csv.QUOTE_ALL)
        writer.writeheader()
        writer.writerows(rows)
    error_path = os.path.join(os.path.dirname(os.path.abspath(args.output_csv_path)), "error_EntraID_users.txt")
    with open(error_path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(errors))

    matched = sum(1 for r in rows if r["EntraID_Status"] == 1)
    with_mgr = sum(1 for r in rows if r["ManagerEmail"])
    print(f"Done in {(time.time() - started) / 60:.1f} min: {len(rows)} members, {matched} found in Entra, "
          f"{with_mgr} with a supervisor, {len(errors)} throttled. Wrote {args.output_csv_path}")

    # The names and NetIDs found, beside the lookup, so the history can be recorded later from the two files
    # (for a lookup made on a workstation and handed to the server's daily job; see record_history_from_files)
    people_path = people_file(args.output_csv_path)
    with open(people_path, "w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh, quoting=csv.QUOTE_ALL)
        writer.writerow(["kind", "key", "first", "last", "display"])
        writer.writerows([["name", *n] for n in names] + [["netid", u, n, "", ""] for u, n in netids]
                         + [["group", g, name, "", ""] for g, name in sorted(group_names.items())]
                         + [["detail", u, f, v, ""] for u, f, v in details])
    print(f"{len(group_names)} group names written beside the lookup.")

    if not args.no_history:
        record_history_from_files(args.output_csv_path, run_date)


if __name__ == "__main__":
    main()
