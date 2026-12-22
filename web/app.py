"""The dashboard site: the dashboard page and its data, behind Auth0 sign-in.

The page (dashboard/full_template.html, in the image) holds no data. It asks /api/v1/<view> for each view, which
this app answers from PostgreSQL as the site's read-only role (agol_site, the PG* variables; the queries are
dashboard/queries.py). It never touches ArcGIS Online. It writes one thing only, and only when it is set up for it: a
maintainer's "Mark as sent" on the Notices page (D-0211, 2B), into schema site_write as its own role (below).

Who gets in (fail closed: with neither setting, nobody does):
  AUTH_REQUIRED_ROLE    a role the Auth0 user must have, read from the ID token's AUTH_ROLES_CLAIM
  AUTH_ALLOWED_EMAILS   comma-separated email addresses let in without the role

Settings (environment, or .env beside the repository):
  AUTH0_DOMAIN, AUTH0_CLIENT_ID, AUTH0_CLIENT_SECRET   the Auth0 application (Regular Web Application)
  AUTH_ROLES_CLAIM      the custom claim that carries roles (an Auth0 Action adds it), e.g. https://example.edu/roles
  SESSION_SECRET        a long random string that signs the session cookie
  PUBLIC_URL            the site's address, for the sign-in callback and sign-out (e.g. https://agol.example.edu)
  AGOL_OUTPUT_DIR       where the daily job leaves its pages and progress files (default data/)
  PGHOST, PGDATABASE, PGUSER, PGPASSWORD   the database, as the site's read-only role
  AGOL_WEB_ENV=development and AUTH_DISABLED=1         sign-in off, for a local test only; refused otherwise

The one write, "Mark as sent" on the Notices page (fail closed: without every one of these, the button is not shown and
the endpoint refuses):
  AUTH_MAINTAINER_EMAILS   comma-separated addresses that may record a send (signed in, with a verified address)
  SITE_WRITE_PGUSER, SITE_WRITE_PGPASSWORD   a role that may only INSERT into and SELECT from schema site_write's
                           notice_export and notice_sent (same PGHOST and PGDATABASE). Not agol_site, which stays read-only.

Run:  uvicorn web.app:app --host 0.0.0.0 --port 8000
"""
import asyncio
import collections
import json
import os
import re
import secrets
import sys
import threading
import time

import psycopg
from dotenv import load_dotenv
from fastapi import Body, FastAPI, HTTPException, Query, Request
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, Response, JSONResponse, RedirectResponse, StreamingResponse
from starlette.middleware.sessions import SessionMiddleware

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
load_dotenv(os.path.join(REPO, ".env"), override=False)

OUTPUT_DIR = os.environ.get("AGOL_OUTPUT_DIR") or os.path.join(REPO, "data")
TEMPLATE = os.path.join(REPO, "dashboard", "full_template.html")
EDITIONS = ("full", "published")
sys.path.insert(0, os.path.join(REPO, "dashboard"))
sys.path.insert(0, REPO)
import agol_pg  # noqa: E402
import queries  # noqa: E402   the views, in Postgres SQL (kubernetes-config#289 phases 4 and 6)

DEV = os.environ.get("AGOL_WEB_ENV") == "development"
AUTH_DISABLED = os.environ.get("AUTH_DISABLED") == "1"
if AUTH_DISABLED and not DEV:
    sys.exit("AUTH_DISABLED=1 is only allowed with AGOL_WEB_ENV=development (a local test). Refusing to start.")

AUTH0_DOMAIN = os.environ.get("AUTH0_DOMAIN", "")
REQUIRED_ROLE = os.environ.get("AUTH_REQUIRED_ROLE", "").strip()
ROLES_CLAIM = os.environ.get("AUTH_ROLES_CLAIM", "").strip()
ALLOWED_EMAILS = {e.strip().lower() for e in os.environ.get("AUTH_ALLOWED_EMAILS", "").split(",") if e.strip()}
PUBLIC_URL = os.environ.get("PUBLIC_URL", "").rstrip("/")
MAINTAINER_EMAILS = {e.strip().lower() for e in os.environ.get("AUTH_MAINTAINER_EMAILS", "").split(",") if e.strip()}
SITE_WRITE_USER = os.environ.get("SITE_WRITE_PGUSER", "").strip()
SITE_WRITE_PASSWORD = os.environ.get("SITE_WRITE_PGPASSWORD", "")
SESSION_SECRET = os.environ.get("SESSION_SECRET") or (secrets.token_urlsafe(48) if DEV else "")
if not SESSION_SECRET:
    sys.exit("SESSION_SECRET is not set. Refusing to start.")
SESSION_HOURS = 8

app = FastAPI(title="AGOL Cleanup Dashboard", docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(GZipMiddleware, minimum_size=2048)
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET, max_age=SESSION_HOURS * 3600,
                   same_site="lax", https_only=not DEV)

oauth = None
if not AUTH_DISABLED:
    from authlib.integrations.starlette_client import OAuth
    if not (AUTH0_DOMAIN and os.environ.get("AUTH0_CLIENT_ID") and os.environ.get("AUTH0_CLIENT_SECRET")):
        sys.exit("AUTH0_DOMAIN, AUTH0_CLIENT_ID and AUTH0_CLIENT_SECRET must be set (or AUTH_DISABLED=1 in development).")
    oauth = OAuth()
    oauth.register("auth0", client_id=os.environ["AUTH0_CLIENT_ID"], client_secret=os.environ["AUTH0_CLIENT_SECRET"],
                   server_metadata_url=f"https://{AUTH0_DOMAIN}/.well-known/openid-configuration",
                   client_kwargs={"scope": "openid profile email"})


def allowed(claims):
    """True if the signed-in user may see the dashboards: the required role, or an allowed email. Fail closed."""
    roles = claims.get(ROLES_CLAIM) if ROLES_CLAIM else None
    roles = roles if isinstance(roles, list) else ([roles] if roles else [])
    email = (claims.get("email") or "").lower()
    by_role = bool(REQUIRED_ROLE) and REQUIRED_ROLE in roles
    by_email = bool(email) and claims.get("email_verified", True) and email in ALLOWED_EMAILS
    return by_role or by_email


def current_user(request: Request):
    if AUTH_DISABLED:
        return {"email": "local test (sign-in off)", "name": "local test"}
    user = request.session.get("user")
    if user and user.get("expires", 0) > time.time():
        return user
    return None


def require_user(request: Request):
    user = current_user(request)
    if not user:
        raise HTTPException(status_code=401)
    return user


@app.exception_handler(401)
async def unauthorized(request: Request, exc):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": "sign in first"}, status_code=401)
    return RedirectResponse(f"/login?next={request.url.path}")


def callback_url(request: Request):
    return (PUBLIC_URL or str(request.base_url).rstrip("/")) + "/callback"


@app.get("/login")
async def login(request: Request, next: str = "/"):
    if AUTH_DISABLED:
        return RedirectResponse("/")
    request.session["next"] = next if next.startswith("/") and not next.startswith("//") else "/"
    return await oauth.auth0.authorize_redirect(request, callback_url(request))


@app.get("/callback")
async def callback(request: Request):
    if AUTH_DISABLED:
        return RedirectResponse("/")
    token = await oauth.auth0.authorize_access_token(request)
    claims = token.get("userinfo") or {}
    if not allowed(claims):
        request.session.clear()
        return HTMLResponse("<h1>Not authorized</h1><p>Your account is signed in but has not been given access to this "
                            "dashboard. Ask the maintainer for access.</p><p><a href='/logout'>Sign out</a></p>", status_code=403)
    request.session["user"] = {"email": claims.get("email"), "name": claims.get("name"), "expires": time.time() + SESSION_HOURS * 3600,
                               "email_verified": claims.get("email_verified", True) is not False}
    return RedirectResponse(request.session.pop("next", "/"))


@app.get("/logout")
async def logout(request: Request):
    request.session.clear()
    if AUTH_DISABLED:
        return RedirectResponse("/")
    from urllib.parse import urlencode
    back = PUBLIC_URL or str(request.base_url).rstrip("/")
    return RedirectResponse(f"https://{AUTH0_DOMAIN}/v2/logout?" + urlencode({"client_id": os.environ["AUTH0_CLIENT_ID"], "returnTo": back}))


def output_file(name):
    path = os.path.join(OUTPUT_DIR, name)
    if not os.path.exists(path):
        raise HTTPException(status_code=503, detail="No data yet: the daily job has not published the site's database.")
    return path


def page(request: Request, edition: str):
    user = require_user(request)
    # the page carries only its edition; it asks /api/v1/... for everything else
    html = open(TEMPLATE, encoding="utf-8").read().replace("/*__DATA__*/null", json.dumps({"edition": edition}))
    who = (user.get("email") or user.get("name") or "").replace("<", "&lt;")
    bar = (f'<div style="position:fixed;top:6px;right:10px;font:12px system-ui;opacity:.8;z-index:99">{who} · '
           f'<a href="/{"published" if edition == "full" else ""}">{"published edition" if edition == "full" else "full edition"}</a> · '
           f'<a href="/logout">sign out</a></div>')
    head, sep, tail = html.rpartition("</body>")
    html = head + bar + sep + tail if sep else html + bar   # the built page may have no </body>
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


@app.get("/", response_class=HTMLResponse)
async def full(request: Request):
    return page(request, "full")


@app.get("/published", response_class=HTMLResponse)
async def published(request: Request):
    return page(request, "published")


class _PgSession:
    """This thread's Postgres connection, as the views take it (execute), with close() leaving it open for the next
    request on the thread. A broken connection is opened again on the next request."""
    def __init__(self, con):
        self.con = con
        self.used = False

    def execute(self, *a, **kw):
        # A connection left open across a Postgres restart only shows it is dead when used ("SSL SYSCALL error: EOF
        # detected"): every worker thread then failed one page with "The data could not be loaded" (21 December 2026).
        # On the request's first statement, open it again and retry once. Later statements are not retried: a view
        # half run on another connection could mix two states of the data.
        first, self.used = not self.used, True
        try:
            return self.con.execute(*a, **kw)
        except psycopg.OperationalError:
            if not first or not (self.con.closed or self.con.broken):
                raise
            _pg.con = self.con = queries.connect("agol site")
            return self.con.execute(*a, **kw)

    def close(self):
        pass


_pg = threading.local()


def site_pg():
    """A session on Postgres as the site's own role (agol_site, read-only): one connection per worker thread."""
    con = getattr(_pg, "con", None)
    if con is None or con.closed or con.broken:
        _pg.con = con = queries.connect("agol site")
    return _PgSession(con)


def serving_db():
    """Where the views read: Postgres, as the site's role (site_pg)."""
    return site_pg()


# Each view's answer, kept in this process until the data changes (kubernetes-config#347, 21 December 2026: pages took
# 10-80 s, every time, for data that changes when a job or the sweep copies a table). The data's version is the newest
# copy into Postgres (synced_at in each writer's _pg_sync; the site tables' build in public._pg_sync_log): when it
# moves, every kept answer is stale and goes. Kept as the JSON bytes sent, least recently used out first, up to
# AGOL_VIEW_CACHE_MB in all (the pod's limit is 1 GiB, and the backup view alone peaks near 450 MB while it is
# worked out). Browsers are still told no-store: this is the server's memory, not theirs.
VIEW_CACHE_BYTES = int(float(os.environ.get("AGOL_VIEW_CACHE_MB", "200")) * 1024 * 1024)
_VERSION_PARTS = {"public._pg_sync": "SELECT MAX(synced_at) FROM public._pg_sync",
                  "sweep._pg_sync": "SELECT MAX(synced_at) FROM sweep._pg_sync",
                  "ledger._pg_sync": "SELECT MAX(synced_at) FROM ledger._pg_sync",
                  "public._pg_sync_log": "SELECT MAX(logged_at) FROM public._pg_sync_log WHERE source = 'site'",
                  # a send recorded on the Notices page (D-0211, 2B): the page shows it at once
                  "site_write.notice_sent": "SELECT MAX(recorded_at)::timestamp FROM site_write.notice_sent"}


class ViewCache:
    """Answers by (view, key, edition), each with the data version it was worked out for, least recently used out
    first past max_bytes. One answer is worked out at a time per entry: a second request for it waits for the first
    rather than working it out again beside it (two at once took the site past its memory limit, 21 December 2026)."""
    def __init__(self, max_bytes):
        self.max_bytes = max_bytes
        self.entries = collections.OrderedDict()   # key -> (version, body)
        self.size = 0
        self.lock = threading.Lock()
        self.building = {}                         # key -> Lock
        self.hits = self.misses = 0

    def get(self, key, version):
        with self.lock:
            e = self.entries.get(key)
            if e is None or e[0] != version:
                return None
            self.entries.move_to_end(key)
            self.hits += 1
            return e[1]

    def put(self, key, version, body):
        with self.lock:
            # a new version makes every kept answer stale
            for k in [k for k, (v, _) in self.entries.items() if v != version]:
                self.size -= len(self.entries.pop(k)[1])
            old = self.entries.pop(key, None)
            if old:
                self.size -= len(old[1])
            if len(body) > self.max_bytes:
                return
            self.entries[key] = (version, body)
            self.size += len(body)
            while self.size > self.max_bytes:
                self.size -= len(self.entries.popitem(last=False)[1][1])

    def answer(self, key, version, work):
        """The kept body for key at version, or work() -> body (None: nothing to keep), kept."""
        body = self.get(key, version)
        if body is not None:
            return body
        with self.lock:
            gate = self.building.setdefault(key, threading.Lock())
        with gate:
            body = self.get(key, version)   # worked out while this request waited
            if body is not None:
                return body
            with self.lock:
                self.misses += 1
            body = work()
            if body is not None and version is not None:
                self.put(key, version, body)
            return body


_view_cache = ViewCache(VIEW_CACHE_BYTES)


def data_version(cur):
    """The newest copy of any table into Postgres, as text; None when it cannot be read (nothing is then kept)."""
    try:
        have = [r[0] for r in cur.execute("SELECT x FROM unnest(%s::text[]) AS x WHERE to_regclass(x) IS NOT NULL",
                                          [list(_VERSION_PARTS)]).fetchall()]
        if not have:
            return None
        sql = "SELECT GREATEST(" + ", ".join(f"({_VERSION_PARTS[h]})" for h in have) + ")"
        v = cur.execute(sql).fetchone()[0]
        return None if v is None else str(v)
    except psycopg.Error:
        return None


def _json_body(data):
    return JSONResponse(data).body


def cached_view(name, key, edition, run):
    """A view's answer as a response: kept per data version (ViewCache); 404 when the view has none."""
    cur = serving_db()
    try:
        version = data_version(cur)
        body = _view_cache.answer((name, key, edition), version, lambda: (lambda d: None if d is None else _json_body(d))(run(cur)))
    finally:
        cur.close()
    if body is None:   # e.g. a view the database has no data for yet
        raise HTTPException(status_code=404)
    return Response(body, media_type="application/json", headers={"Cache-Control": "no-store"})


@app.get("/api/v1/contacts")
def contacts_data(request: Request, affiliations: str = "", owners: bool = False, format: str = "json"):
    """Current people, one row each, for a message to ArcGIS Online users (full edition only): a summary, or with
    format=csv the list as a file. affiliations is a list separated by "|". Read-only."""
    require_user(request)
    cur = serving_db()
    try:
        data = queries.contacts(cur, True, [a for a in affiliations.split("|") if a], owners)
    finally:
        cur.close()
    if data is None:
        raise HTTPException(status_code=404)
    if format != "csv":
        return JSONResponse({"summary": data["summary"], "count": len(data["rows"])}, headers={"Cache-Control": "no-store"})
    import csv
    import io
    buf = io.StringIO()
    out = csv.writer(buf)
    out.writerow(data["columns"])
    out.writerows(data["rows"])
    name = f"AGOL-contacts_{time.strftime('%Y%m%d-%H%M')}.csv"
    return Response(buf.getvalue().encode("utf-8-sig"), media_type="text/csv",   # utf-8-sig: Excel reads accents right
                    headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})


@app.get("/api/v1/search")
def search_data(request: Request, q: str = ""):
    """People matching q, for the search box (full edition only). Read-only."""
    require_user(request)
    cur = serving_db()
    try:
        data = queries.search(cur, True, q)
    finally:
        cur.close()
    return JSONResponse(data or {"q": q, "count": 0, "people": []}, headers={"Cache-Control": "no-store"})


@app.get("/api/v1/selection")
def selection_data(request: Request, date: str = "created", year_from: int | None = None, year_to: int | None = None,
                   tiers: str = "", never: bool = False):
    """Layers for proposed deletion by period (full edition only): tiers is a list separated by "|". Read-only."""
    require_user(request)
    cur = serving_db()
    try:
        data = queries.selection(cur, True, date=date, year_from=year_from, year_to=year_to,
                                 tiers=[x for x in tiers.split("|") if x], never=never)
    finally:
        cur.close()
    if data is None:
        raise HTTPException(status_code=404)
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@app.get("/api/v1/list/{kind}")
def list_data(request: Request, kind: str, format: str = "json", sort: str = "feature_gb", desc: bool = True, offset: int = 0,
              q: str = "", classification: str = "", login: str = "", signin: str = "", role: str = "", owns: str = "",
              projected: str = "", item_type: str = "", owner_status: str = "", viewed: str = "", share: str = "", tier: str = "",
              lifeboat: str = "", kind_: str = Query("", alias="type"), reason: str = "", release: str = "", held: str = "",
              egroup: str = "", egroup_state: str = "", current: str = "", named_only: str = "", groups: str = ""):
    """Every account (kind=accounts) or item (kind=items), filtered and sorted, a page at a time, or with format=csv
    every matching row as a file (full edition only; 7 December 2026). Read-only."""
    require_user(request)
    if kind not in ("accounts", "items", "removed", "entragroups"):
        raise HTTPException(status_code=404)
    import csv
    import io
    as_csv = format in ("csv", "all")   # all: every matching row as JSON, for "select all that match"
    cur = serving_db()
    try:
        if kind == "accounts":
            data = queries.account_list(cur, True, q=q, classification=classification, login=login, signin=signin, role=role,
                                        owns=owns, projected=projected, lifeboat=lifeboat, sort=sort, desc=desc, offset=offset, csv_out=as_csv,
                                        egroup=egroup, egroup_state=egroup_state, groups=groups)
        elif kind == "entragroups":   # every Entra group, with its members now and lost (kubernetes-config#234)
            data = queries.entra_group_list(cur, True, q=q, current=current, named_only=named_only, sort=sort, desc=desc,
                                            offset=offset, csv_out=as_csv)
        elif kind == "removed":
            data = queries.removed_list(cur, True, q=q, kind=kind_, reason=reason, release=release, held=held, sort=sort, desc=desc,
                                        offset=offset, csv_out=as_csv)
        else:
            data = queries.item_list(cur, True, q=q, item_type=item_type, owner_status=owner_status, viewed=viewed, share=share,
                                     tier=tier, lifeboat=lifeboat, sort=sort, desc=desc, offset=offset, csv_out=as_csv)
    finally:
        cur.close()
    if data is None:
        raise HTTPException(status_code=404)
    if format == "all":
        return JSONResponse({"total": data["total"], "rows": data["rows"]}, headers={"Cache-Control": "no-store"})
    if as_csv:
        out = io.StringIO()
        if data["rows"]:
            w = csv.DictWriter(out, fieldnames=list(data["rows"][0].keys()))
            w.writeheader()
            w.writerows(data["rows"])
        name = f"agol-{kind}_{data['as_of']}.csv"
        return Response("﻿" + out.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


@app.get("/api/v1/evidence/{kind}/{key}")
def evidence_data(request: Request, kind: str, key: str, format: str = "json"):
    """The audit trail of one item, account or group, or of a deletion set (kubernetes-config#236); format=csv for a
    set: every frozen piece of evidence, with its hash, as a file. Read-only."""
    require_user(request)
    if kind not in ("item", "account", "group", "set"):
        raise HTTPException(status_code=404)
    cur = serving_db()
    try:
        data = queries.evidence(cur, True, kind, key)
    finally:
        cur.close()
    if data is None:
        raise HTTPException(status_code=404)
    if kind == "set" and format == "csv":
        import csv
        import io
        out = io.StringIO()
        w = csv.DictWriter(out, fieldnames=list(data["rows"][0].keys()))
        w.writeheader()
        w.writerows(data["rows"])
        return Response("﻿" + out.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="evidence_{key}.csv"', "Cache-Control": "no-store"})
    return JSONResponse(data, headers={"Cache-Control": "no-store"})


# The 30-day notice (D-0210, D-0211, 21 December 2026; dashboard/queries.py notice_due, tools/notice.py).
#
# The file for the CRM: the list of who is due a notice now, one row per recipient, with its batch id. Downloading it
# records nothing (a GET changes nothing). The batch is recorded either on the workstation (tools/notice.py record --csv
# <file>, then sent --batch <id> --on <day>), or here by a maintainer's "Mark as sent" (2B), which records the batch and
# its send date together.
#
# "Mark as sent" is this site's only write, so it is narrow and fails closed:
#   - only a signed-in maintainer (AUTH_MAINTAINER_EMAILS, a verified address) may use it;
#   - only from this site's own pages: the Origin (or Referer) must be the site's, the body must be JSON (a form on
#     another site cannot send that without the browser asking first), and it must carry this session's token
#     (/api/v1/notice-write), compared in constant time;
#   - it writes as its own role (SITE_WRITE_PGUSER), which may only insert into and read schema site_write. Never the
#     ledger schema: tools/ledger_pg.py replaces that whole from the workstation's file, which would lose the row. The
#     workstation copies site_write's rows into its ledger (tools/notice.py pull), so the ledger stays the one record;
#   - a batch it has not been given (no ledger or site row) is recorded only if the list due now still makes that same
#     batch id, so what is recorded is what was downloaded; and a batch is sent once, whichever side recorded it.
NOTICE_BATCH_RE = re.compile(r"^N\d{8}-[0-9a-f]{8}$")


def _notice_file(cur):
    due = queries.notice_due(cur)
    if due is None:
        raise HTTPException(status_code=404)
    return due


@app.get("/api/v1/notice-csv")
def notice_csv(request: Request):
    """Who is due a 30-day notice now, as the CRM's file (full edition only). Records nothing."""
    require_user(request)
    cur = serving_db()
    try:
        due = _notice_file(cur)
    finally:
        cur.close()
    if not due["file_rows"]:
        raise HTTPException(status_code=404, detail="Nobody is due a notice.")
    return Response(queries.notice_csv(due["file_rows"], due["batch_id"]).encode("utf-8"), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="AGOL-notices_{due["batch_id"]}.csv"',
                             "Cache-Control": "no-store"})


def is_maintainer(user):
    email = (user.get("email") or "").strip().lower()
    return bool(MAINTAINER_EMAILS) and bool(email) and email in MAINTAINER_EMAILS and user.get("email_verified", True) is not False


def _origin(url):
    from urllib.parse import urlsplit
    p = urlsplit(url or "")
    return f"{p.scheme}://{p.netloc}".lower() if p.scheme and p.netloc else ""


def same_origin(request: Request):
    """True when the request came from one of this site's own pages."""
    want = _origin(PUBLIC_URL or str(request.base_url))
    got = request.headers.get("origin") or _origin(request.headers.get("referer", ""))
    return bool(want) and got.lower() == want


def csrf_token(request: Request):
    tok = request.session.get("csrf")
    if not tok:
        tok = request.session["csrf"] = secrets.token_urlsafe(32)
    return tok


def site_write_pg():
    """A connection as the site's writing role, or None when it is not set up."""
    if not (SITE_WRITE_USER and SITE_WRITE_PASSWORD):
        return None
    return psycopg.connect("", user=SITE_WRITE_USER, password=SITE_WRITE_PASSWORD, connect_timeout=5, autocommit=True,
                           application_name="agol site write", options="-c search_path=site_write")


def notice_write_state(user, cur):
    """(may this user record a send here, why not)."""
    if not MAINTAINER_EMAILS or not (SITE_WRITE_USER and SITE_WRITE_PASSWORD):
        return False, "The site's write path is not set up: record sends on the workstation (tools/notice.py)."
    if not is_maintainer(user):
        return False, "Only a maintainer can record a send here."
    try:
        ok = cur.execute("SELECT to_regclass('site_write.notice_sent') IS NOT NULL AND to_regclass('site_write.notice_export') IS NOT NULL").fetchone()[0]
    except psycopg.Error:
        ok = False
    if not ok:
        return False, "The site's write tables are not there yet: record sends on the workstation (tools/notice.py)."
    return True, ""


@app.get("/api/v1/notice-write")
def notice_write(request: Request):
    """Whether the signed-in user may use "Mark as sent", and the token its request must carry."""
    user = require_user(request)
    cur = serving_db()
    try:
        ok, why = notice_write_state(user, cur)
    finally:
        cur.close()
    return JSONResponse({"can_write": ok, "why": why, "token": csrf_token(request) if ok else None},
                        headers={"Cache-Control": "no-store"})


@app.post("/api/v1/notice-sent")
def notice_sent(request: Request, body: dict = Body(...)):
    """Records that a notice batch was sent, on a day: a maintainer only, from this site's page (see above)."""
    import datetime
    user = require_user(request)
    if not is_maintainer(user):
        raise HTTPException(status_code=403, detail="Only a maintainer can record a send.")
    if not same_origin(request) or not (request.headers.get("content-type") or "").lower().startswith("application/json"):
        raise HTTPException(status_code=403, detail="Not from this site's page.")
    tok = request.session.get("csrf") or ""
    if not tok or not secrets.compare_digest(str(request.headers.get("x-csrf-token") or ""), tok):
        raise HTTPException(status_code=403, detail="The page's token is missing or old: reload the page.")
    batch_id, sent_on = str(body.get("batch_id") or ""), str(body.get("sent_on") or "")
    if not NOTICE_BATCH_RE.match(batch_id):
        raise HTTPException(status_code=400, detail="Not a notice batch id.")
    try:
        day = datetime.date.fromisoformat(sent_on)
    except ValueError:
        raise HTTPException(status_code=400, detail="The send date must be YYYY-MM-DD.") from None
    lookup = datetime.datetime.strptime(batch_id[1:9], "%Y%m%d").date()
    if day > datetime.date.today() or day < lookup:
        raise HTTPException(status_code=400, detail=f"The send date must be between the batch's Entra lookup ({lookup}) and today.")
    cur = serving_db()
    try:
        ok, why = notice_write_state(user, cur)
        if not ok:
            raise HTTPException(status_code=503, detail=why)
        known, sent = queries.notice_batch_state(cur, batch_id)
        if sent:
            raise HTTPException(status_code=409, detail=f"Batch {batch_id} was recorded as sent on {sent['sent_on']} already.")
        recips = None
        if not known:   # not recorded anywhere: only the list due now, if it is still this batch
            due = _notice_file(cur)
            if due["batch_id"] != batch_id:
                raise HTTPException(status_code=409, detail=(
                    f"The list due now is no longer batch {batch_id} (it is {due['batch_id'] or 'empty'}): the data changed "
                    "since the file was downloaded. Record the file you sent on the workstation: tools/notice.py record --csv <file>."))
            recips, rule = due["recipients"], due["rule"]
    finally:
        cur.close()
    who = (user.get("email") or "").strip().lower()
    deadline = day + datetime.timedelta(days=queries.NOTICE_DAYS)
    con = site_write_pg()
    if con is None:
        raise HTTPException(status_code=503, detail="The site's write path is not set up.")
    try:
        with con.transaction():
            if recips:
                for o in recips:
                    con.execute("""INSERT INTO site_write.notice_export (batch_id, exported_at, role, account_key, recipient_email,
                                   student_email, entra_status, items, groups_owned, feature_gb, file_gb, rule, recorded_by)
                                   VALUES (%s, now(), %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                                [batch_id, o["role"], o["_key"].lower(), o["email"], o["student_email"], o["entra_status"],
                                 int(o["items"] or 0), int(o["groups_owned"] or 0), float(o["feature_gb"] or 0),
                                 float(o["file_gb"] or 0), rule, who])
            con.execute("INSERT INTO site_write.notice_sent (batch_id, sent_on, deadline, recorded_at, recorded_by) "
                        "VALUES (%s, %s, %s, now(), %s)", [batch_id, day, deadline, who])
    except psycopg.errors.UniqueViolation:
        raise HTTPException(status_code=409, detail=f"Batch {batch_id} was recorded as sent already.") from None
    finally:
        con.close()
    return JSONResponse({"batch_id": batch_id, "sent_on": day.isoformat(), "deadline": deadline.isoformat(),
                         "recorded": "batch and send" if recips else "send"}, headers={"Cache-Control": "no-store"})


@app.get("/api/v1/{view}")
def view_data(request: Request, view: str, edition: str = "full"):
    """One view's data from the database. A plain def: FastAPI runs it in a worker thread, as DuckDB blocks."""
    require_user(request)
    if view not in queries.VIEWS or edition not in EDITIONS:
        raise HTTPException(status_code=404)
    return cached_view(view, None, edition, lambda cur: queries.VIEWS[view](cur, named=edition == "full"))


@app.get("/api/v1/{view}/{key}")
def keyed_view_data(request: Request, view: str, key: str, edition: str = "full"):
    """One item of a view, e.g. an account's page. 404 when there is no such item or the edition does not show it."""
    require_user(request)
    if view not in queries.KEYED_VIEWS or edition not in EDITIONS:
        raise HTTPException(status_code=404)
    return cached_view(view, key, edition, lambda cur: queries.KEYED_VIEWS[view](cur, named=edition == "full", key=key))


@app.get("/api/status")
async def status(request: Request):
    require_user(request)
    path = os.path.join(OUTPUT_DIR, "last_run.json")
    return JSONResponse(json.load(open(path)) if os.path.exists(path) else {"run_id": None})


def newest_report(job, paths):
    """A run's newest report: from Postgres (agol_pg, #289 phase 2) or its JSON file, whichever was written last
    (a run on an image from before phase 2 writes only the file). None when there is neither; "unreadable" when the
    only one there cannot be read. The report says where it came from ("source")."""
    import datetime as dt
    found = []
    pg = agol_pg.latest(job)
    if pg and pg.get("at"):
        found.append({**pg, "source": "postgres"})
    bad = False
    for path in paths:
        if os.path.exists(path):
            try:
                found.append({**json.load(open(path, encoding="utf-8")), "source": "file"})
            except (ValueError, OSError):
                bad = True
    found = [b for b in found if isinstance(b.get("at"), str)]
    if not found:
        return "unreadable" if bad else None
    try:
        return max(found, key=lambda b: dt.datetime.fromisoformat(b["at"]))
    except (ValueError, TypeError):
        return "unreadable"


# Pushed to the page (#289 phase 2): a background thread listens to Postgres; each report a run saves bumps its job's
# count here, and every open page's stream (/api/live-events) sees the change within a second and redraws that part.
_live_seen = {job: 0 for job in agol_pg.JOBS}
_live_stop = threading.Event()


def _on_live(job):
    for j in ([job] if job in _live_seen else list(_live_seen)):   # None (connected again): everything
        _live_seen[j] += 1


@app.on_event("startup")
def _start_listener():
    if agol_pg.configured():
        threading.Thread(target=agol_pg.listen, args=(_on_live, _live_stop), daemon=True, name="pg-listen").start()


@app.on_event("shutdown")
def _stop_listener():
    _live_stop.set()


@app.get("/api/live-events")
async def live_events(request: Request):
    """Server-sent events: "live" with the jobs that reported, as they report. Off (204) where Postgres is not
    configured: the page then asks every 15 seconds, as before."""
    require_user(request)
    if not agol_pg.configured():
        return Response(status_code=204)

    async def stream():
        seen, quiet = dict(_live_seen), 0
        yield "retry: 10000\n\n"
        while not await request.is_disconnected():
            changed = [j for j, v in _live_seen.items() if seen.get(j) != v]
            if changed:
                seen = dict(_live_seen)
                yield f"event: live\ndata: {json.dumps(changed)}\n\n"
                quiet = 0
            elif quiet >= 20:
                yield ": still here\n\n"   # keeps the connection open through the proxy
                quiet = 0
            quiet += 1
            await asyncio.sleep(1)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


SWEEP_LIVE = "lifeboat-sweep-live.json"   # written by the Lifeboat sweep on this volume (tools/lifeboat_check.beat)
SWEEP_STALL_MINUTES = {"checking": 7, "reading": 45}   # no word for longer than this: stalled (a planned wait: 30 past its end)


@app.get("/api/sweep-live")
def sweep_live(request: Request):
    """Where the sweep is right now, from its heartbeat (no hand-over needed), and whether it has stalled: 1A of
    8 December 2026, after the sweep hung all night with nothing on the site to show it."""
    require_user(request)
    import datetime as dt
    b = newest_report("lifeboat-sweep", [os.path.join(OUTPUT_DIR, SWEEP_LIVE)])
    if b is None:
        return JSONResponse({"state": None}, headers={"Cache-Control": "no-store"})
    if b == "unreadable":
        return JSONResponse({"state": "unreadable", "stalled": True}, headers={"Cache-Control": "no-store"})
    try:
        now = dt.datetime.now(dt.timezone.utc)
        age = (now - dt.datetime.fromisoformat(b["at"])).total_seconds() / 60
        if b.get("state") == "waiting" and b.get("until"):
            stalled = (now - dt.datetime.fromisoformat(b["until"])).total_seconds() / 60 > 30
        else:
            # checking: no heartbeat (written every 30 s) for 7 minutes, or no item finished for 5 (the sweep restarts then)
            stalled = age > SWEEP_STALL_MINUTES.get(b.get("state"), 30) or (b.get("state") == "checking" and (b.get("quiet_seconds") or 0) >= 300)
    except (ValueError, KeyError, TypeError, OSError):
        return JSONResponse({"state": "unreadable", "stalled": True}, headers={"Cache-Control": "no-store"})
    return JSONResponse({**b, "age_minutes": round(age, 1), "stalled": stalled}, headers={"Cache-Control": "no-store"})


DEPS_LIVE = "item-dependencies-live.json"   # written by tools/item_dependencies.py beside the site's database
DEPS_LIVE_OLD = "dependency-map-live.json"   # its name before the rename of 8 December 2026 (a run on an older image)


@app.get("/api/deps-live")
def deps_live(request: Request):
    """Where the item dependencies' run is right now (Dan, 8 December 2026), and whether a running one has gone quiet
    (no word for 10 minutes: it writes every 200 items)."""
    require_user(request)
    import datetime as dt
    # the file under both names: a run started on an image from before the rename writes the old one
    b = newest_report("item-dependencies", [os.path.join(OUTPUT_DIR, DEPS_LIVE), os.path.join(OUTPUT_DIR, DEPS_LIVE_OLD)])
    if b is None:
        return JSONResponse({"state": None}, headers={"Cache-Control": "no-store"})
    if b == "unreadable":
        return JSONResponse({"state": "unreadable"}, headers={"Cache-Control": "no-store"})
    try:
        age = (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(b["at"])).total_seconds() / 60
    except (ValueError, KeyError, TypeError, OSError):
        return JSONResponse({"state": "unreadable"}, headers={"Cache-Control": "no-store"})
    return JSONResponse({**b, "age_minutes": round(age, 1), "quiet": b.get("state") == "running" and age > 10},
                        headers={"Cache-Control": "no-store"})


@app.get("/healthz")
async def healthz():
    """For the cluster's probes: up, and whether the daily job has published the site's database. No data."""
    return {"ok": True, "site_db": "postgres"}
