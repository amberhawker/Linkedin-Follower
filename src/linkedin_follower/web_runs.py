import asyncio
import json
import logging
import os
import sqlite3
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import uuid4
from zipfile import ZipFile

from linkedin_follower.Enrich import Enrichinator, read_people
from linkedin_follower.browser_driver import BrowserDriver
from linkedin_follower.discovery import DiscoveredProfile, discover_profiles
from linkedin_follower.hatz import HatzAdapter
from linkedin_follower.live_chrome import LiveChrome
from linkedin_follower.platforms import PLATFORMS
from linkedin_follower.search_scraper import SearchScraper
from linkedin_follower.state import RunState

logger = logging.getLogger(__name__)
MAX_UPLOAD = 10 * 1024 * 1024


@dataclass
class RunOptions:
    platform: str
    organization_column: str
    skip_columns: list[str]
    stop_column: str
    company_search: dict | None = None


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
                created TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY, run_id TEXT NOT NULL REFERENCES runs(id), data TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS events_run ON events(run_id, id);
            UPDATE runs SET state = 'interrupted' WHERE state IN ('running', 'stopping');
        """)

    def new(self, run_id, options, people, *, discovered=()):
        with self.db:
            self.db.execute("INSERT INTO runs (id, options, people) VALUES (?, ?, ?)",
                            (run_id, json.dumps(asdict(options)), people))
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

    def history(self):
        return [self.decode(row) for row in self.db.execute("SELECT * FROM runs ORDER BY rowid DESC")]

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

    def upload_path(self, run_id):
        return self.uploads / f"{run_id}.xlsx"


class RunManager:
    def __init__(self, state_dir, execute):
        self.store = RunStore(state_dir / "web")
        self.execute = execute
        self.task = None
        self.run_id = None
        self.stop_event = None
        self.listeners = set()
        self.frame = None
        self.live = None

    def changed(self):
        for listener in self.listeners:
            listener.set()

    def start(self, run):
        self.store.update(run["id"], "running")
        self.run_id = run["id"]
        self.stop_event = asyncio.Event()
        self.task = asyncio.create_task(self.run(run))
        self.changed()

    def stop(self):
        self.store.update(self.run_id, "stopping")
        self.stop_event.set()
        self.changed()

    async def run(self, run):
        run_id = run["id"]
        options = RunOptions(**run["options"])
        state = "failed"
        completed = 0
        stopped_platforms = ()

        def publish(event):
            self.store.add_event(run_id, event)
            self.changed()

        def on_status(status):
            platform = PLATFORMS.get(status.platform)
            completed_item = bool(platform and status.status in platform.completed_outcomes)
            self.store.add_event(run_id, {"type": "status", **asdict(status)}, completed_item)
            self.changed()

        def set_frame(frame):
            self.frame = frame
            self.changed()

        self.live = LiveChrome(publish, set_frame)
        try:
            kwargs = {}
            if options.company_search is not None:
                kwargs["discovered"] = [
                    DiscoveredProfile(**event["profile"]) for event in self.store.events(run_id)
                    if event["type"] == "discovered"
                ]
            result = await self.execute(self.store.upload_path(run_id), options, self.stop_event, on_status,
                                        self.live, **kwargs)
            completed = len(result.completed_urls)
            stopped_platforms = result.stopped_platforms
            state = {"cancelled": "cancelled", "platform_block": "platform_stopped", None: "finished"}[result.stop_reason]
        except asyncio.CancelledError:
            state = "interrupted"
            completed = None
            raise
        except Exception as exc:
            completed = None
            logger.error("Web run failed (%s).", type(exc).__name__)
            publish({"type": "log", "message": "Run failed. Check the worker terminal for details."})
        finally:
            try:
                await self.live.close()
            finally:
                try:
                    self.store.update(run_id, state, completed, stopped_platforms)
                except sqlite3.Error:
                    logger.error("Could not save the final run state.")
                finally:
                    self.live = None
                    self.run_id = None
                    self.stop_event = None
                    self.changed()

    async def close(self):
        if self.task and not self.task.done():
            self.stop_event.set()
            try:
                await asyncio.wait_for(asyncio.shield(self.task), timeout=10)
            except TimeoutError:
                self.task.cancel()
                await asyncio.gather(self.task, return_exceptions=True)
        self.store.db.close()


def hatz_adapter():
    return HatzAdapter(
        "https://ai.hatz.ai/v1/chat/completions",
        os.environ["HATZ_API_KEY"].strip(), "anthropic.claude-haiku-4-5",
    )


async def real_discovery(options):
    adapter = hatz_adapter()
    try:
        return await asyncio.to_thread(discover_profiles, SearchScraper(), adapter, options)
    finally:
        await adapter.aclose()


def real_runner(state_dir, chrome_path, profile_dir):
    async def execute(path, options, stop_event, on_status, live, *, discovered=None):
        adapter = hatz_adapter()
        try:
            state = RunState(state_dir, PLATFORMS[options.platform], profile_dir=profile_dir)
            runner = Enrichinator(
                adapter, SearchScraper(), BrowserDriver(adapter, chrome_path=chrome_path, live_view=live),
                state, input_path=path, org_name=options.organization_column, skip_cols=options.skip_columns,
                break_name=options.stop_column,
            )
            return await runner.run_parallel(stop_event=stop_event, on_status=on_status, discovered=discovered)
        finally:
            await adapter.aclose()
    return execute


def upload_id():
    return uuid4().hex
