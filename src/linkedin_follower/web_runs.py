import asyncio
import json
import logging
import os
import sqlite3
from collections import deque
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

from linkedin_follower.Enrich import Enrichinator, read_people
from linkedin_follower.account_search import discover_account_profiles
from linkedin_follower.browser_driver import BrowserDriver
from linkedin_follower.discovery import DiscoveredProfile, discover_profiles
from linkedin_follower.hatz import HatzAdapter, HatzProfileMatchError
from linkedin_follower.live_chrome import LiveChrome
from linkedin_follower.run_debug import sink
from linkedin_follower.platforms import PLATFORMS, search_platforms
from linkedin_follower.search_scraper import SearchScraper
from linkedin_follower.setup import BrowserStartupError
from linkedin_follower.state import RunState
from linkedin_follower.web_storage import owner_key

logger = logging.getLogger(__name__)
MAX_UPLOAD = 10 * 1024 * 1024
VERBOSE_LIMIT = 150


@dataclass
class RunOptions:
    platform: str
    organization_column: str
    skip_columns: list[str]
    stop_column: str
    company_search: dict | None = None
    account_search: dict | None = None


def validate_workbook(path, options):
    with ZipFile(path) as workbook:
        if "[Content_Types].xml" not in workbook.namelist() or "xl/workbook.xml" not in workbook.namelist():
            raise ValueError("Not an Excel workbook.")
        if sum(member.file_size for member in workbook.infolist()) > 100 * 1024 * 1024:
            raise ValueError("Workbook is too large when unpacked.")
    people = read_people(path, options.organization_column, set(options.skip_columns), options.stop_column)
    if not people:
        raise ValueError("The spreadsheet has no people in the selected columns.")
    return len(people)


class RunStore:
    def __init__(self, directory):
        directory.mkdir(parents=True, exist_ok=True)
        self.uploads = directory / "uploads"
        self.uploads.mkdir(exist_ok=True)
        self.db = sqlite3.connect(directory / "runs.sqlite3")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY, options TEXT NOT NULL, people INTEGER NOT NULL,
                state TEXT NOT NULL DEFAULT 'ready', completed INTEGER NOT NULL DEFAULT 0,
                stopped_platforms TEXT NOT NULL DEFAULT '[]',
                created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, owner TEXT
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id), data TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS events_run ON events(run_id, id);
            CREATE TABLE IF NOT EXISTS verbose (
                id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id), message TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS verbose_run ON verbose(run_id, id);
            UPDATE runs SET state = 'interrupted' WHERE state IN ('running', 'stopping', 'queued');
        """)
        with self.db:
            if "owner" not in {column["name"] for column in self.db.execute("PRAGMA table_info(runs)")}:
                self.db.execute("ALTER TABLE runs ADD COLUMN owner TEXT")

    def new(self, run_id, options, people, *, discovered=(), owner=None):
        with self.db:
            self.db.execute("INSERT INTO runs (id, options, people, owner) VALUES (?, ?, ?, ?)",
                            (run_id, json.dumps(asdict(options)), people, owner))
            self.db.executemany("INSERT INTO events (run_id, data) VALUES (?, ?)", (
                (run_id, json.dumps({"type": "discovered", "profile": asdict(profile)}))
                for profile in discovered
            ))
        return self.get(run_id)

    def get(self, run_id):
        row = self.db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return self.decode(row) if row else None

    @staticmethod
    def decode(row):
        value = dict(row)
        for key in ("options", "stopped_platforms"):
            value[key] = json.loads(value[key])
        return value

    def history(self, owner=None, *, admin=False):
        if admin:
            rows = self.db.execute("SELECT * FROM runs WHERE owner IS NOT NULL ORDER BY rowid DESC")
        else:
            rows = self.db.execute("SELECT * FROM runs WHERE owner IS ? ORDER BY rowid DESC", (owner,))
        return [self.decode(row) for row in rows]

    def update(self, run_id, state, completed=None, stopped_platforms=()):
        with self.db:
            self.db.execute("UPDATE runs SET state=?, completed=COALESCE(?, completed), stopped_platforms=? WHERE id=?",
                            (state, completed, json.dumps(stopped_platforms), run_id))

    def add_event(self, run_id, event, completed=False):
        with self.db:
            self.db.execute("INSERT INTO events (run_id, data) VALUES (?, ?)", (run_id, json.dumps(event)))
            if completed:
                self.db.execute("UPDATE runs SET completed=completed+1 WHERE id=?", (run_id,))

    def events(self, run_id, after=0):
        return [{"id": row["id"], **json.loads(row["data"])} for row in self.db.execute(
            "SELECT id, data FROM events WHERE run_id=? AND id>? ORDER BY id", (run_id, after),
        )]

    def add_verbose(self, run_id, message):
        with self.db:
            self.db.execute("INSERT INTO verbose (run_id, message) VALUES (?, ?)", (run_id, message[:1000]))
            self.db.execute("""DELETE FROM verbose WHERE run_id=? AND id <= (
                SELECT id FROM verbose WHERE run_id=? ORDER BY id DESC LIMIT 1 OFFSET ?
            )""", (run_id, run_id, VERBOSE_LIMIT))

    def verbose(self, run_id, after=0):
        return [{"id": row["id"], "type": "verbose", "message": row["message"]} for row in self.db.execute(
            "SELECT id, message FROM verbose WHERE run_id=? AND id>? ORDER BY id", (run_id, after),
        )]

    def upload_path(self, run_id, owner=None):
        directory = self.uploads if owner is None else self.uploads / owner_key(owner)
        return directory / f"{run_id}.xlsx"


@dataclass
class ActiveRun:
    run_id: str
    owner: str | None
    task: asyncio.Task
    stop_event: asyncio.Event
    live: LiveChrome | None = None
    frame: dict | None = None


class RunManager:
    def __init__(self, state_dir, execute):
        self.store = RunStore(state_dir / "web")
        self.execute = execute
        self.active = {}
        self.listeners = set()
        self.queue = deque()
        self.closing = False
        self.queue_retry = None

    @property
    def run_id(self):
        return next(iter(self.active), None)

    @property
    def task(self):
        active = self.active.get(self.run_id)
        return active.task if active else None

    def active_run(self, run_id):
        return self.active.get(run_id)

    def active_for_owner(self, owner):
        return next((run_id for run_id, active in self.active.items() if active.owner == owner), None)

    def owner_busy(self, owner):
        return self.active_for_owner(owner) is not None or any(run["owner"] == owner for run in self.queue)

    def live_for(self, run_id):
        active = self.active_run(run_id)
        return active.live if active else None

    def frame_for(self, run_id):
        active = self.active_run(run_id)
        return active.frame if active else None

    def changed(self):
        for listener in self.listeners:
            listener.set()

    def start(self, run, *, allow_queue=False):
        if allow_queue and self.owner_busy(run["owner"]):
            self.store.update(run["id"], "queued")
            self.queue.append(run)
            self.start_next()
            self.changed()
            return
        self.launch(run)

    def launch(self, run):
        self.store.update(run["id"], "running")
        run_id = run["id"]
        stop_event = asyncio.Event()
        self.active[run_id] = ActiveRun(
            run_id, run["owner"], asyncio.create_task(self.run(run)), stop_event,
        )
        self.changed()

    def start_next(self):
        if self.closing or not self.queue:
            return
        run = next((queued for queued in self.queue if self.active_for_owner(queued["owner"]) is None), None)
        if run is None:
            return
        if self.queue_retry is not None:
            self.queue_retry.cancel()
            self.queue_retry = None
        try:
            self.launch(run)
        except sqlite3.Error:
            logger.error("Could not start the next queued run.")
            self.queue_retry = asyncio.get_running_loop().call_later(1, self.start_next)
        else:
            self.queue.remove(run)

    def queue_position(self, run_id):
        target = next((run for run in self.queue if run["id"] == run_id), None)
        if target is None:
            return None
        position = 0
        for queued in self.queue:
            if queued["owner"] == target["owner"]:
                position += 1
            if queued["id"] == run_id:
                return position
        return None

    def cancel_queued(self, run_id):
        self.store.update(run_id, "cancelled")
        self.queue = deque(run for run in self.queue if run["id"] != run_id)
        self.start_next()
        self.changed()

    def stop(self, run_id):
        active = self.active_run(run_id)
        if active is None:
            raise KeyError(run_id)
        self.store.update(run_id, "stopping")
        active.stop_event.set()
        self.changed()

    async def run(self, run):
        run_id = run["id"]
        active = self.active[run_id]
        options = RunOptions(**run["options"])
        state = "failed"
        completed = 0
        stopped_platforms = ()
        loop = asyncio.get_running_loop()

        def add_verbose(message):
            if run_id in self.active:
                try:
                    self.store.add_verbose(run_id, message)
                except sqlite3.Error:
                    logger.warning("Could not save verbose output.")
                else:
                    self.changed()

        def publish(event):
            self.store.add_event(run_id, event)
            self.changed()

        def on_status(status):
            platform = PLATFORMS.get(status.platform)
            completed_item = bool(platform and status.status in platform.completed_outcomes)
            self.store.add_event(run_id, {"type": "status", **asdict(status)}, completed_item)
            self.changed()

        def set_frame(frame):
            if run_id in self.active:
                active.frame = frame
                self.changed()

        active.live = LiveChrome(publish, set_frame)
        token = sink.set(lambda message: loop.call_soon_threadsafe(add_verbose, message))
        try:
            kwargs = {}
            if options.company_search is not None or options.account_search is not None:
                kwargs["discovered"] = [
                    DiscoveredProfile(**event["profile"]) for event in self.store.events(run_id)
                    if event["type"] == "discovered"
                ]
            if run["owner"] is not None:
                kwargs["owner"] = run["owner"]
            result = await self.execute(
                self.store.upload_path(run_id, run["owner"]), options, active.stop_event, on_status, active.live,
                **kwargs,
            )
            completed = len(result.completed_urls)
            stopped_platforms = result.stopped_platforms
            state = {"cancelled": "cancelled", "platform_block": "platform_stopped", None: "finished"}[result.stop_reason]
        except asyncio.CancelledError:
            state = "interrupted"
            completed = None
            raise
        except (BrowserStartupError, HatzProfileMatchError) as exc:
            completed = None
            logger.error("%s", exc)
            publish({"type": "log", "message": str(exc)})
        except Exception as exc:
            completed = None
            logger.error("Web run failed (%s).", type(exc).__name__)
            publish({"type": "log", "message": "Run failed. Check the worker terminal for details."})
        finally:
            sink.reset(token)
            try:
                await active.live.close()
            finally:
                try:
                    self.store.update(run_id, state, completed, stopped_platforms)
                except sqlite3.Error:
                    logger.error("Could not save the final run state.")
                finally:
                    self.active.pop(run_id, None)
                    self.start_next()
                    self.changed()

    async def close(self):
        self.closing = True
        if self.queue_retry is not None:
            self.queue_retry.cancel()
        tasks = [active.task for active in self.active.values() if not active.task.done()]
        for active in self.active.values():
            active.stop_event.set()
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=10)
            except TimeoutError:
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
        self.store.db.close()


def hatz_adapter():
    return HatzAdapter(
        "https://ai.hatz.ai/v1/chat/completions",
        os.environ["HATZ_API_KEY"].strip(), "anthropic.claude-haiku-4-5",
    )


async def real_discovery(options, **kwargs):
    adapter = hatz_adapter()
    try:
        return await asyncio.to_thread(discover_profiles, SearchScraper(), adapter, options, **kwargs)
    finally:
        await adapter.aclose()


async def real_account_discovery(options, **kwargs):
    adapter = hatz_adapter()
    try:
        return await discover_account_profiles(adapter, options, **kwargs)
    finally:
        await adapter.aclose()


def real_runner(state_dir, chrome_path, profile_dir, *, users=None):
    async def execute(path, options, stop_event, on_status, live, *, discovered=None, owner=None):
        adapter = hatz_adapter()
        try:
            root, chrome_profile = users.paths(owner) if users is not None else (state_dir, profile_dir)
            state = RunState(root, search_platforms(options.platform)[0], profile_dir=chrome_profile)
            runner = Enrichinator(
                adapter, SearchScraper(), BrowserDriver(adapter, chrome_path=chrome_path, live_view=live),
                state, input_path=path, org_name=options.organization_column, skip_cols=options.skip_columns,
                break_name=options.stop_column, single_browser=users is not None, platform_selection=options.platform,
            )
            return await runner.run_parallel(stop_event=stop_event, on_status=on_status, discovered=discovered)
        finally:
            await adapter.aclose()
    return execute


def upload_id():
    return uuid4().hex
