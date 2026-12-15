import argparse
import asyncio
import csv
import hmac
import io
import json
import logging
import math
import os
import secrets
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from threading import Event
from urllib.parse import parse_qs

import uvicorn
from anyio import CancelScope
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from openpyxl import Workbook
from pydantic import BaseModel, Field, ValidationError
from websockets.exceptions import ConnectionClosed

from linkedin_follower.Enrich import EXPORT_INPUT_COLUMNS, EXPORT_INPUT_SHEET, EXPORT_RESULTS_SHEET
from linkedin_follower.account_search import (
    ACCOUNT_FIELD_LIMIT, ACCOUNT_INFO_LIMIT, MAX_ACCOUNT_SEARCH_PEOPLE, AccountPerson, AccountSearch,
)
from linkedin_follower.discovery import DEFAULT_LIMIT, MAX_LIMIT, CompanySearch
from linkedin_follower.hatz import HatzProfileMatchError
from linkedin_follower.platforms import ALL_PLATFORMS, LINKEDIN, PLATFORMS, platform_choices
from linkedin_follower.run_debug import progress_sink, sink
from linkedin_follower.web_access import CloudflareAccess
from linkedin_follower.web_runs import (
    MAX_UPLOAD, VERBOSE_LIMIT, RunManager, RunOptions, real_account_discovery, real_discovery, real_runner, upload_id,
    validate_workbook,
)
from linkedin_follower.web_storage import UserStorage

COOKIE = "follower_session"
ASSETS = Path(__file__).with_name("web_assets")
LOOPBACK = {"127.0.0.1", "::1", "localhost"}
MAX_DISCOVERY_BODY = 256 * 1024
logger = logging.getLogger(__name__)


@dataclass
class DiscoveryJob:
    id: str
    platform: str = LINKEDIN.key
    kind: str = "company"
    stop: Event = field(default_factory=Event)
    state: str = "searching"
    searched: int = 0
    rejected: int = 0
    matches: list = field(default_factory=list)
    run: dict | None = None
    error: str | None = None
    log: deque = field(default_factory=lambda: deque(maxlen=100))
    verbose: deque = field(default_factory=lambda: deque(maxlen=VERBOSE_LIMIT))
    log_count: int = 0

    def add_log(self, message, verbose):
        if self.state == "searching" and not self.stop.is_set():
            self.log_count += 1
            buffer = self.verbose if verbose else self.log
            buffer.append({"id": self.log_count, "message": message[:1000], "verbose": verbose})

    def view(self):
        return {"id": self.id, "platform": self.platform, "kind": self.kind, "state": self.state,
                "searched": self.searched, "rejected": self.rejected,
                "log": sorted((*self.log, *self.verbose), key=lambda line: line["id"]),
                "profiles": [asdict(profile) for profile in self.matches],
                "run": self.run, "error": self.error}


class DiscoveryRequest(BaseModel):
    company: str = Field(max_length=150)
    roles: list[str] = Field(max_length=10)
    location: str = Field(default="", max_length=150)
    limit: int | None = Field(default=DEFAULT_LIMIT, ge=1, le=MAX_LIMIT)
    platform: str = LINKEDIN.key


class AccountPersonRequest(BaseModel):
    name: str = Field(max_length=ACCOUNT_FIELD_LIMIT)
    organization: str = Field(default="", max_length=ACCOUNT_FIELD_LIMIT)
    info: str = Field(default="", max_length=ACCOUNT_INFO_LIMIT)


class AccountSearchRequest(BaseModel):
    people: list[AccountPersonRequest] = Field(min_length=1, max_length=MAX_ACCOUNT_SEARCH_PEOPLE)
    platform: str = ALL_PLATFORMS


def same_origin(connection):
    origin = connection.headers.get("origin")
    scheme = "https" if connection.url.scheme in {"https", "wss"} else "http"
    return origin == f"{scheme}://{connection.url.netloc}"


def page(title, content):
    return HTMLResponse(f"""<!doctype html><html lang="en"><meta charset="utf-8">
        <meta name="viewport" content="width=device-width, initial-scale=1">
        <title>{title} · Follower</title><link rel="stylesheet" href="/dashboard.css">
        {content}</html>""")


def login_page(failed=False):
    warning = '<p role="alert">Wrong password.</p>' if failed else ""
    response = page("Sign in", f"""<main class="login">
        <header class="app-header"><h1>Follower</h1><span class="muted">Sign in</span></header>{warning}
        <form method="post" action="/login"><label>Password
        <input name="password" type="password" autocomplete="current-password" required autofocus></label>
        <button class="primary">Sign in</button></form></main>""")
    response.status_code = 401 if failed else 200
    return response


def dashboard(default_platform):
    def platform_options(selected):
        return "".join(f'<option value="{key}"{" selected" if key == selected else ""}>'
                       f'{PLATFORMS[key].name if key in PLATFORMS else "All"}</option>' for key in platform_choices())

    platforms = platform_options(default_platform)
    account_platforms = platform_options(ALL_PLATFORMS)
    return page("Dashboard", f"""<main><header class="app-header">
        <div class="brand"><h1>Follower<span class="brand-mark" aria-hidden="true">↗</span></h1>
        <p class="brand-context">{" / ".join(platform.name for platform in PLATFORMS.values())}</p></div>
        <div class="readout" role="status"><span id="run-code">Run —</span>
        <span id="run-platform">—</span><span id="run-count">0 done</span><strong id="run-state">Idle</strong></div></header>
        <div class="layout"><section class="setup-panel" aria-labelledby="setup-heading">
        <h2 id="setup-heading"><span class="section-index" aria-hidden="true">01</span>New run</h2>
        <label class="source-field" for="source">Input<select id="source">
        <option value="workbook">Workbook</option><option value="company">People search</option>
        <option value="accounts">Account search</option></select>
        </label>
        <form id="setup"><label>Workbook <input type="file" id="workbook" accept=".xlsx" required></label>
        <label>Search platform <select name="platform">{platforms}</select></label>
        <details><summary>Workbook columns</summary><div class="column-fields">
        <label>Organization column <input name="organization_column" value="Organization" required></label>
        <label>Skip columns (comma-separated) <input name="skip_columns" value="Phone"></label>
        <label>Stop at column <input name="stop_column" value="Data Confidence"></label>
        </div></details>
        </form>
        <form id="company-search" hidden>
        <label>Search platform <select name="platform">{platforms}</select></label>
        <label>Company <input name="company" maxlength="150" required></label>
        <label>Roles (comma-separated) <input name="roles" maxlength="1500" required></label>
        <label>Location (optional) <input name="location" maxlength="150"></label>
        <label class="find-all"><input name="find_all" type="checkbox"> Find all</label>
        <label>Maximum people <input name="limit" type="number" min="1" max="{MAX_LIMIT}" value="{DEFAULT_LIMIT}" required></label>
        </form>
        <form id="account-search" hidden novalidate>
        <label>Search platform <select name="platform">{account_platforms}</select></label>
        <label>People <textarea name="people" rows="7" required aria-describedby="account-people-help"></textarea></label>
        <p class="field-help" id="account-people-help">One person per line (up to {MAX_ACCOUNT_SEARCH_PEOPLE}): name | company (optional) | info (optional). A name alone rarely has enough evidence.</p>
        </form>
        <div class="actions prepare-actions"><button class="primary" id="validate" form="setup">Validate workbook</button>
        <button class="primary" id="discover" form="company-search" hidden>Find people</button>
        <button class="primary" id="find-accounts" form="account-search" hidden>Find accounts</button>
        <button id="cancel-search" type="button" hidden>Cancel search</button>
        </div><p id="notice" role="status"></p>
        <div class="history-field">
        <label>Run history <select id="history"><option value="">No run</option></select></label>
        <a id="export" hidden>Export CSV</a></div></section>
        <section class="display" aria-labelledby="chrome-heading"><div class="heading"><h2 id="chrome-heading"><span class="section-index" aria-hidden="true">02</span>Live Chrome</h2><span id="mode">View only</span></div>
        <div id="screen"><canvas id="chrome" tabindex="0" hidden aria-label="Live Chrome view"></canvas>
        <textarea id="clip" aria-hidden="true" tabindex="-1"></textarea>
        <p id="placeholder">Chrome opens when you start a run</p></div>
        <p id="login-status" role="status" hidden></p>
        <div class="actions"><button id="control" disabled aria-pressed="false">Take control</button>
        <button id="recheck" disabled>Recheck login</button></div></section>
        <section class="wide profiles-panel" aria-labelledby="profiles-heading"><div class="heading"><h2 id="profiles-heading"><span class="section-index" aria-hidden="true">03</span>Profiles</h2>
        <a id="export-sheet" hidden>Export Excel (.xlsx)</a></div>
        <div class="table" role="region" aria-label="Profiles table" tabindex="0"><table><thead><tr><th>Person</th><th>Organization</th><th>Platform</th><th>Status</th></tr></thead>
        <tbody id="profiles"></tbody></table></div>
        <p class="empty-state" id="profiles-empty">Validate a workbook or find people to see profiles here.</p>
        <div class="run-controls"><footer id="summary">Total · 0 people · 0 done</footer>
        <div class="actions run-actions"><button class="primary" type="button" id="start" disabled>Start run</button>
        <button type="button" id="stop" disabled>Stop</button></div></div>
        <p id="discovery-start-note" hidden>Start run saves these URLs for later runs and opens profiles in your
        Chrome, skipping profiles already completed. It tries each profile's connection, friend, or follow action.
        Nothing is sent before you start the run.</p></section>
        <section class="wide log-panel" aria-labelledby="log-heading"><div class="heading"><h2 id="log-heading"><span class="section-index" aria-hidden="true">04</span>Event log</h2>
        <button id="verbose" type="button" disabled aria-pressed="false">Verbose</button></div>
        <p class="empty-state" id="log-empty">Run activity will appear here.</p><ol id="log"></ol></section></div></main>
        <script src="/dashboard.js" defer></script>""")


def create_app(state_dir, *, password, execute, default_platform=LINKEDIN.key, discover=real_discovery,
               discover_accounts=real_account_discovery, access=None, admins=()):
    token = secrets.token_urlsafe(32)

    @asynccontextmanager
    async def lifespan(app):
        app.state.manager = RunManager(state_dir, execute)
        app.state.discovery_locks = {}
        app.state.discovery_jobs = {}
        app.state.discovery_tasks = {}
        try:
            yield
        finally:
            for job in app.state.discovery_jobs.values():
                job.stop.set()
            if app.state.discovery_tasks:
                await asyncio.gather(*app.state.discovery_tasks.values(), return_exceptions=True)
            await app.state.manager.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    def allowed(connection):
        if not password:
            return True
        return hmac.compare_digest(connection.cookies.get(COOKIE, "").encode(), token.encode())

    async def access_user(connection):
        return await access.identity(connection.headers.get("Cf-Access-Jwt-Assertion"))

    def manager(connection):
        if access is None and not allowed(connection):
            raise HTTPException(401, "Sign in first.")
        return app.state.manager

    def owner_of(request):
        return request.state.owner if access is not None else None

    def run_for(current, run_id, owner, *, administer=False):
        run = current.store.get(run_id)
        if run is None or (run["owner"] != owner and not (
            administer and owner in admins and run["owner"] is not None
        )):
            raise HTTPException(404, "Run not found.")
        return run

    def run_view(current, run, owner):
        active = current.active_run(run["id"]) is not None
        if access is None:
            view = {key: value for key, value in run.items() if key != "owner"}
            view["active"] = active
            return view
        view = {
            **run,
            "queue_position": current.queue_position(run["id"]),
            "active": active,
        }
        if run["owner"] == owner:
            return {**view, "owned": True}
        return {**view, "owned": False, "options": {"platform": run["options"]["platform"]}}

    def active_for(current, owner):
        return current.active_for_owner(owner)

    @app.middleware("http")
    async def protect(request, call_next):
        if access is not None:
            request.state.owner = await access_user(request)
            if request.state.owner is None:
                return Response(status_code=401)
        elif not password and request.url.hostname not in LOOPBACK:
            return Response(status_code=403)
        if request.method == "POST" and (
            request.headers.get("sec-fetch-site") in {"cross-site", "same-site"}
            or (request.headers.get("origin") is not None and not same_origin(request))
        ):
            return Response(status_code=403)
        response = await call_next(request)
        response.headers.update({
            "Cache-Control": "no-store",
            "Referrer-Policy": "same-origin",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; "
                                       "frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
        })
        return response

    @app.get("/")
    async def home(request: Request):
        return dashboard(default_platform) if access is not None or allowed(request) else RedirectResponse("/login")

    @app.get("/login")
    async def login_form(request: Request):
        return RedirectResponse("/") if access is not None or allowed(request) else login_page()

    @app.post("/login")
    async def sign_in(request: Request):
        if access is not None or not password:
            return RedirectResponse("/", 303)
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > 4096:
                return login_page(failed=True)
            data.extend(chunk)
        submitted = parse_qs(data.decode(errors="replace")).get("password", [""])[0]
        if not hmac.compare_digest(submitted.encode(), password.encode()):
            return login_page(failed=True)
        response = RedirectResponse("/", 303)
        response.set_cookie(COOKIE, token, httponly=True, samesite="strict", secure=request.url.scheme == "https")
        return response

    @app.get("/dashboard.css")
    async def stylesheet():
        return FileResponse(ASSETS / "dashboard.css", media_type="text/css")

    @app.get("/dashboard.js")
    async def script(request: Request):
        manager(request)
        return FileResponse(ASSETS / "dashboard.js", media_type="text/javascript")

    @app.get("/api/runs")
    async def history(request: Request):
        current = manager(request)
        owner = owner_of(request)
        runs = current.store.history(owner, admin=owner in admins)
        response = {"runs": [run_view(current, run, owner) for run in runs], "active": active_for(current, owner)}
        if access is not None:
            response["multi_user"] = True
        return response

    @app.post("/api/runs", status_code=201)
    async def upload(
        request: Request, platform: str = LINKEDIN.key, organization_column: str = "Organization",
        skip_columns: str = "Phone", stop_column: str = "Data Confidence",
    ):
        current = manager(request)
        if platform not in platform_choices() or not organization_column.strip():
            raise HTTPException(422, "Choose a supported platform and an organization column.")
        options = RunOptions(platform, organization_column, [col.strip() for col in skip_columns.split(",") if col.strip()],
                             stop_column)
        run_id = upload_id()
        owner = owner_of(request)
        path = current.store.upload_path(run_id, owner)
        path.parent.mkdir(parents=True, exist_ok=True)
        saved = False
        try:
            size = 0
            with path.open("xb") as workbook:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > MAX_UPLOAD:
                        raise HTTPException(413, "Workbooks must be 10 MB or smaller.")
                    workbook.write(chunk)
            try:
                people = await asyncio.to_thread(validate_workbook, path, options)
            except Exception:
                raise HTTPException(422, "Cannot read an .xlsx with people in the selected columns. Check the workbook and column names.") from None
            run = current.store.new(run_id, options, people, owner=owner)
            saved = True
            return run_view(current, run, owner)
        finally:
            if not saved:
                path.unlink(missing_ok=True)

    async def discovery_payload(request):
        data = bytearray()
        async for chunk in request.stream():
            if len(data) + len(chunk) > MAX_DISCOVERY_BODY:
                raise HTTPException(413, f"Discovery search requests must be {MAX_DISCOVERY_BODY // 1024} KB or smaller.")
            data.extend(chunk)
        try:
            return json.loads(data)
        except ValueError as exc:
            raise HTTPException(422, "Enter valid discovery search fields.") from exc

    def company_from_payload(payload):
        try:
            fields = DiscoveryRequest.model_validate(payload)
        except ValidationError as exc:
            raise HTTPException(422, "Enter valid company search fields.") from exc
        try:
            return CompanySearch(fields.company, tuple(fields.roles), fields.location, fields.limit, fields.platform)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    async def company_query(request):
        return company_from_payload(await discovery_payload(request))

    async def discovery_query(request):
        payload = await discovery_payload(request)
        if not isinstance(payload, dict) or "people" not in payload:
            return company_from_payload(payload)
        try:
            fields = AccountSearchRequest.model_validate(payload)
        except ValidationError as exc:
            raise HTTPException(422, "Enter valid account search fields.") from exc
        try:
            return AccountSearch(tuple(
                AccountPerson(person.name, person.organization, person.info) for person in fields.people
            ), fields.platform)
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc

    def save_discovery(current, query, owner, matches):
        discovery = {"company_search" if isinstance(query, CompanySearch) else "account_search": asdict(query)}
        options = RunOptions(query.platform, "Organization", ["Phone"], "Data Confidence", **discovery)
        people = len({match.person_key for match in matches})
        run = current.store.new(upload_id(), options, people, discovered=matches, owner=owner)
        return run_view(current, run, owner)

    def discovery_lock_for(owner):
        if owner not in app.state.discovery_locks:
            app.state.discovery_locks[owner] = asyncio.Lock()
        return app.state.discovery_locks[owner]

    @app.post("/api/discover", status_code=201)
    async def discover_company(request: Request):
        current = manager(request)
        query = await company_query(request)
        lock = discovery_lock_for(owner_of(request))
        if lock.locked():
            raise HTTPException(409, "A company search is already running.")
        async with lock:
            try:
                matches = await discover(query)
            except HatzProfileMatchError as exc:
                raise HTTPException(502, str(exc)) from exc
        if not matches:
            platform = PLATFORMS.get(query.platform)
            label = f"{platform.name} " if platform else ""
            raise HTTPException(404, f"No matching {label}profiles found.")
        return save_discovery(current, query, owner_of(request), matches)

    @app.post("/api/discovery-jobs", status_code=202)
    async def start_discovery(request: Request):
        current = manager(request)
        query = await discovery_query(request)
        account_search = isinstance(query, AccountSearch)
        label = "Account search" if account_search else "People search"
        owner = owner_of(request)
        lock = discovery_lock_for(owner)
        if lock.locked():
            raise HTTPException(409, "A discovery search is already running.")
        await lock.acquire()
        kind = "accounts" if account_search else "company"
        job = app.state.discovery_jobs[owner] = DiscoveryJob(upload_id(), platform=query.platform, kind=kind)
        loop = asyncio.get_running_loop()

        def progress(searched, matches, rejected=0):
            if job.state == "searching" and not job.stop.is_set():
                job.searched, job.matches, job.rejected = searched, matches, rejected

        async def find():
            verbose_token = sink.set(lambda message: loop.call_soon_threadsafe(job.add_log, message, True))
            progress_token = progress_sink.set(lambda message: loop.call_soon_threadsafe(job.add_log, message, False))
            try:
                search = discover_accounts if account_search else discover
                matches = await search(query, stop_check=job.stop.is_set,
                                       progress=lambda *args: loop.call_soon_threadsafe(progress, *args))
                if not job.stop.is_set():
                    job.matches = matches
                    if matches:
                        job.run = save_discovery(current, query, owner, matches)
                        for line in job.log:
                            current.store.add_event(job.run["id"], {"type": "log", "message": line["message"]})
                        for line in job.verbose:
                            current.store.add_verbose(job.run["id"], line["message"])
                    job.state = "ready" if matches else "empty"
            except Exception as exc:
                logger.warning("%s failed (%s).", label, type(exc).__name__)
                if not job.stop.is_set():
                    job.error = str(exc) if isinstance(exc, HatzProfileMatchError) else f"{label} failed. Try again."
                    job.state = "failed"
            finally:
                progress_sink.reset(progress_token)
                sink.reset(verbose_token)
                lock.release()
                if app.state.discovery_tasks.get(owner) is asyncio.current_task():
                    app.state.discovery_tasks.pop(owner, None)

        app.state.discovery_tasks[owner] = asyncio.create_task(find())
        return job.view()

    def discovery_for(request, job_id):
        manager(request)
        job = app.state.discovery_jobs.get(owner_of(request))
        if job is None or job.id != job_id:
            raise HTTPException(404, "People search not found.")
        return job

    @app.get("/api/discovery-jobs/{job_id}")
    async def discovery_progress(request: Request, job_id: str):
        return discovery_for(request, job_id).view()

    @app.post("/api/discovery-jobs/{job_id}/cancel")
    async def cancel_discovery(request: Request, job_id: str):
        job = discovery_for(request, job_id)
        if job.state == "searching":
            job.stop.set()
            job.state = "cancelled"
            job.matches = []
        return job.view()

    @app.post("/api/runs/{run_id}/start", status_code=202)
    async def start(request: Request, run_id: str):
        current = manager(request)
        owner = owner_of(request)
        run = run_for(current, run_id, owner)
        if run["state"] != "ready" or (access is None and current.active_for_owner(None)):
            raise HTTPException(409, "Only one run may be active, and a saved run can only start once.")
        current.start(run, allow_queue=access is not None)
        return run_view(current, current.store.get(run_id), owner)

    @app.post("/api/runs/{run_id}/stop", status_code=202)
    async def stop(request: Request, run_id: str):
        current = manager(request)
        owner = owner_of(request)
        run = run_for(current, run_id, owner, administer=True)
        if run["state"] == "queued":
            current.cancel_queued(run_id)
        elif current.active_run(run_id) is not None:
            current.stop(run_id)
        else:
            raise HTTPException(409, "That run is not active.")
        return run_view(current, current.store.get(run_id), owner)

    def run_results(current, run):
        discovery_search = run["options"].get("company_search") or run["options"].get("account_search")
        results = {}
        for event in current.store.events(run["id"]):
            if discovery_search and event["type"] == "discovered":
                profile = event["profile"]
                identity = (profile["name"], profile["organization"], profile.get("platform", LINKEDIN.key))
                results[(identity, profile["url"])] = (
                    "matched", profile["url"], profile["role"], profile.get("info", "")
                )
            elif event["type"] == "status":
                person = event["person"]
                identity = (person["name"], person["organization"], event["platform"])
                key = (identity, event["url"] if discovery_search else None)
                role, info = results[key][2:4] if key in results else (None, "")
                results[key] = (event["status"], event["url"], role, info)
        return results

    @app.get("/api/runs/{run_id}/results.csv")
    async def export(request: Request, run_id: str):
        current = manager(request)
        run = run_for(current, run_id, owner_of(request))
        output = io.StringIO()
        writer = csv.writer(output)
        writer.writerow(("name", "organization", "platform", "status", "url"))
        for (person, _), (status, url, _, _) in run_results(current, run).items():
            writer.writerow(csv_cell(value) for value in (*person, status, url))
        return Response(output.getvalue(), media_type="text/csv",
                        headers={"Content-Disposition": f'attachment; filename="results-{run_id}.csv"'})

    @app.get("/api/runs/{run_id}/results.xlsx")
    async def export_sheet(request: Request, run_id: str):
        current = manager(request)
        run = run_for(current, run_id, owner_of(request))
        if not (run["options"].get("company_search") or run["options"].get("account_search")):
            raise HTTPException(404, "This run has no discovery results.")
        workbook = Workbook()
        upload = workbook.active
        upload.title = EXPORT_INPUT_SHEET
        upload.append(EXPORT_INPUT_COLUMNS)
        results = workbook.create_sheet(EXPORT_RESULTS_SHEET)
        account_search = bool(run["options"].get("account_search"))
        results.append(("Name", "Organization", "Info" if account_search else "Role", "Platform", "URL", "Status"))
        workbook.active = results
        for ((name, organization, platform), _), (status, url, role, info) in run_results(current, run).items():
            append_sheet_text(upload, (organization, url))
            append_sheet_text(results, (name, organization, info if account_search else role, platform, url, status))
        output = io.BytesIO()
        workbook.save(output)
        return Response(output.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                        headers={"Content-Disposition": f'attachment; filename="results-{run_id}.xlsx"'})

    @app.websocket("/ws/{run_id}")
    async def stream(socket: WebSocket, run_id: str):
        owner = await access_user(socket) if access is not None else None
        authenticated = owner is not None if access is not None else (
            allowed(socket) and (password or socket.url.hostname in LOOPBACK)
        )
        if not authenticated or not same_origin(socket):
            await socket.close(code=1008)
            return
        current = app.state.manager
        try:
            run_for(current, run_id, owner)
        except HTTPException:
            await socket.close(code=1008)
            return
        await socket.accept()
        changed = asyncio.Event()
        changed.set()
        current.listeners.add(changed)
        verbose = False

        async def send():
            cursor, verbose_cursor, last_run, last_frame = 0, 0, None, None
            while True:
                await changed.wait()
                changed.clear()
                run = run_view(current, current.store.get(run_id), owner)
                for event in current.store.events(run_id, cursor):
                    await socket.send_json(event)
                    cursor = event["id"]
                if verbose:
                    for event in current.store.verbose(run_id, verbose_cursor):
                        await socket.send_json(event)
                        verbose_cursor = event["id"]
                active = active_for(current, owner)
                if last_run != (run, active):
                    last_run = (run, active)
                    await socket.send_json({"type": "run", "run": run, "active": active})
                frame = current.frame_for(run_id)
                if frame is not last_frame:
                    last_frame = frame
                    await socket.send_json(frame if frame else {"type": "frame_clear"})

        async def receive():
            nonlocal verbose
            while True:
                try:
                    event = await socket.receive_json()
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("type") == "verbose":
                    verbose = event.get("enabled") is True
                    changed.set()
                    continue
                live = current.live_for(run_id)
                if not isinstance(event, dict) or current.active_run(run_id) is None or live is None:
                    continue
                match event.get("type"):
                    case "control":
                        enabled = live.control(socket, event.get("enabled") is True)
                        await socket.send_json({"type": "control", "enabled": enabled})
                    case "recheck":
                        if live.login:
                            live.recheck.set()
                    case "copy":
                        text = await live.copy(socket, event.get("cut") is True)
                        if text:
                            await socket.send_json({"type": "clipboard", "text": text})
                    case "mouse" | "key" | "text":
                        if command := input_command(event):
                            await live.input(socket, *command)

        tasks = [asyncio.create_task(send()), asyncio.create_task(receive())]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                task.result()
        except (WebSocketDisconnect, ConnectionClosed, OSError):
            pass
        finally:
            current.listeners.discard(changed)
            if (live := current.live_for(run_id)) is not None:
                live.control(socket, False)
            for task in tasks:
                task.cancel()
            with CancelScope(shield=True):
                await asyncio.gather(*tasks, return_exceptions=True)

    return app


def append_sheet_text(sheet, values):
    sheet.append(values)
    for cell in sheet[sheet.max_row]:
        if cell.value is not None:
            cell.data_type = "s"


def csv_cell(value):
    value = value or ""
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@")) or value.startswith(("\t", "\r", "\n")) else value


def input_command(event):
    def numeric(key):
        value = event.get(key)
        return type(value) in (int, float) and abs(value) <= 10000 and math.isfinite(value)

    match event["type"]:
        case "text":
            text = event.get("text")
            if isinstance(text, str) and 0 < len(text) <= 1024:
                return "Input.insertText", {"text": text}
        case "mouse":
            kind = event.get("kind")
            if kind in ("mousePressed", "mouseReleased", "mouseMoved", "mouseWheel") and numeric("x") and numeric("y"):
                params = {"type": kind, "x": event["x"], "y": event["y"]}
                buttons = event.get("buttons")
                held = ((1, "left"), (2, "right"), (4, "middle"), (8, "back"), (16, "forward"))
                if type(buttons) is int and 0 <= buttons <= 31:
                    params["buttons"] = buttons
                    if kind == "mouseMoved":
                        button = event.get("button")
                        changed = ("left", "middle", "right", "back", "forward")
                        if type(button) is int and 0 <= button < len(changed):
                            params["button"] = changed[button]
                        else:
                            params["button"] = next((name for mask, name in held if buttons & mask), "none")
                if kind in ("mousePressed", "mouseReleased"):
                    params.update(button="left", clickCount=1)
                elif kind == "mouseWheel":
                    if not numeric("deltaX") or not numeric("deltaY"):
                        return None
                    params.update(deltaX=event["deltaX"], deltaY=event["deltaY"])
                return "Input.dispatchMouseEvent", params
        case "key":
            key, code = event.get("key"), event.get("code")
            kind = event.get("kind")
            if (kind in ("keyDown", "keyUp") and isinstance(key, str) and 0 < len(key) <= 32
                and isinstance(code, str) and len(code) <= 32):
                params = {"type": kind, "key": key, "code": code}
                key_code = event.get("keyCode")
                if type(key_code) is int and 0 <= key_code <= 255:
                    params["windowsVirtualKeyCode"] = key_code
                modifiers = event.get("modifiers")
                if type(modifiers) is int and 0 <= modifiers <= 15:
                    params["modifiers"] = modifiers
                    if kind == "keyDown" and modifiers & 2:
                        commands = {"a": "selectAll", "z": "redo" if modifiers & 8 else "undo", "y": "redo"}
                        if command := commands.get(key.lower()):
                            params["commands"] = [command]
                return "Input.dispatchKeyEvent", params
    return None


def serve(argv):
    parser = argparse.ArgumentParser(prog="run.py serve", description="Run the local Follower dashboard.")
    parser.add_argument("--host", default=os.getenv("WEB_HOST"), help="bind address (default: 127.0.0.1)")
    parser.add_argument("--port", default=os.getenv("WEB_PORT", "8765"), type=int)
    parser.add_argument("--trusted-proxies", default=os.getenv("WEB_TRUSTED_PROXIES", ""),
                        help="trusted proxy IPs or CIDRs, comma-separated, or * (default: disabled)")
    parser.add_argument("--state-dir", type=Path, default=Path("data"))
    parser.add_argument("--chrome-path", type=Path, default=os.getenv("CHROME_PATH"))
    parser.add_argument("--profile-dir", type=Path, default=os.getenv("CHROME_PROFILE_DIR"))
    args = parser.parse_args(argv)
    password = os.getenv("WEB_PASSWORD", "").strip()
    team = os.getenv("CF_ACCESS_TEAM_DOMAIN", "").strip()
    audience = os.getenv("CF_ACCESS_AUD", "").strip()
    try:
        access = CloudflareAccess(team, audience) if team or audience else None
    except ValueError as exc:
        parser.error(str(exc))
    if access is None and not password and args.host not in LOOPBACK:
        parser.error("Set WEB_PASSWORD, or explicitly bind to localhost for passwordless local use.")
    if not os.getenv("HATZ_API_KEY", "").strip():
        parser.error("Set HATZ_API_KEY in .env or the environment before running.")
    default_platform = os.getenv("FOLLOWER_PLATFORM", LINKEDIN.key).strip().lower()
    if default_platform not in platform_choices():
        parser.error(f"Choose a supported FOLLOWER_PLATFORM: {', '.join(platform_choices())}.")
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    state_dir = args.state_dir.expanduser()
    admins = tuple(email.strip().casefold() for email in os.getenv("WEB_ADMIN_EMAILS", "").split(",") if email.strip())
    try:
        users = UserStorage(state_dir, args.profile_dir) if access is not None else None
    except ValueError as exc:
        parser.error(str(exc))
    app = create_app(state_dir, password=password,
                     execute=real_runner(state_dir, args.chrome_path, args.profile_dir, users=users),
                     default_platform=default_platform, access=access, admins=admins)
    trusted_proxies = args.trusted_proxies.strip()
    uvicorn.run(app, host=args.host or "127.0.0.1", port=args.port, proxy_headers=bool(trusted_proxies),
                forwarded_allow_ips=trusted_proxies, access_log=False, ws_max_size=8192)
    return 0
