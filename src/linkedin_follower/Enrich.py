import asyncio
import logging
from collections import defaultdict
from collections.abc import Callable
from contextlib import AsyncExitStack
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Literal

import pandas as pd

from linkedin_follower.discovery import DiscoveredProfile
from linkedin_follower.hatz import HatzTransientProfileMatchError
from linkedin_follower.platforms import PLATFORMS
from linkedin_follower.run_debug import debug
from linkedin_follower.setup import LoginRequiredError
from linkedin_follower.state import RunState

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Person:
    name: str
    organization: str


@dataclass(frozen=True)
class ProfileStatus:
    person: Person
    status: str
    url: str | None = None
    platform: str | None = None
    provider: str | None = None


StatusCallback = Callable[[ProfileStatus], None]
StopReason = Literal["platform_block", "cancelled"]


@dataclass(frozen=True)
class RunResult:
    completed_urls: tuple[str, ...] = ()
    stop_reason: StopReason | None = None
    stopped_platforms: tuple[str, ...] = ()


class Enrichinator:
    def __init__(
        self, hatz, engine, browser, state: RunState, *,
        input_path: Path = Path("data/unenriched.xlsx"),
        org_name: str = "Organization",
        skip_cols: list[str] | None = None,
        break_name: str = "Data Confidence",
        single_browser: bool = False,
    ):
        self.hatz = hatz
        self.engine = engine
        self.browser = browser
        self.state = state
        self.platform = state.platform
        self.input_path = input_path.expanduser()
        self.org_name = org_name
        self.skip_cols = {"Phone"} if skip_cols is None else set(skip_cols)
        self.break_name = break_name
        self.single_browser = single_browser

    def import_data(self) -> list[Person]:
        return read_people(self.input_path, self.org_name, self.skip_cols, self.break_name)

    async def _search(
        self, people: list[Person], states: dict[str, RunState], queue: asyncio.Queue,
        stop_event: asyncio.Event, stopped_platforms: dict[str, str], emit: StatusCallback,
        discovered: list[DiscoveredProfile] | None,
    ) -> None:
        queued = set()
        selected = self.platform.key

        def search_stopped() -> bool:
            return stop_event.is_set() or selected in stopped_platforms

        async def enqueue(person: Person, state: RunState, url: str, provider: str | None = None) -> None:
            platform_key = state.platform.key
            if skip := stopped_platforms.get(platform_key):
                emit(ProfileStatus(person, skip, url, platform_key, provider))
            elif url in state.completed:
                emit(ProfileStatus(person, "already_completed", url, platform_key, provider))
            elif url in queued:
                emit(ProfileStatus(person, "duplicate", url, platform_key, provider))
            else:
                queued.add(url)
                emit(ProfileStatus(person, "queued", url, platform_key, provider))
                await queue.put((person, state, url))

        if discovered is not None:
            for profile in discovered:
                if stop_event.is_set():
                    return
                self.state.remember(profile.url, profile.name, profile.organization)
                await enqueue(Person(profile.name, profile.organization), self.state, profile.url)
            await queue.put(None)
            return

        for person in people:
            if stop_event.is_set():
                return
            name, org = person.name, person.organization
            selected_cached = False
            for key, state in states.items():
                if url := state.lookup(name, org):
                    selected_cached = selected_cached or key == selected
                    await enqueue(person, state, url)
            if selected_cached or search_stopped():
                continue
            emit(ProfileStatus(person, "searching", platform=selected))
            debug("Worker · %s · searching for %s (%s)", selected, name, org)
            options = await asyncio.to_thread(
                self.engine.search_profile, self.platform.search_query(name, org),
                search_stopped, platform=self.platform,
            )
            if search_stopped():
                continue
            url = None
            if options:
                started = monotonic()
                skipped = False
                try:
                    chosen = await asyncio.to_thread(self.hatz.chud_ai, options, name, org, platform=self.platform)
                except HatzTransientProfileMatchError as exc:
                    debug("Hatz · skipped %s (%s) · %s", name, org, exc)
                    chosen = None
                    skipped = True
                if search_stopped():
                    continue
                url = self.platform.profile_url(chosen) if chosen else None
                candidates = {self.platform.profile_url(result.get("href") or "") for result in options}
                if url not in candidates:
                    url = None
                if not skipped:
                    for candidate in options:
                        candidate_url = self.platform.profile_url(candidate.get("href") or "")
                        if candidate_url and candidate_url != url:
                            debug("Hatz · rejected %s · %s · %s", name, candidate_url,
                                  "not selected" if url else "no verified match")
                debug("Hatz · %s · %s · %.2fs", name, url or "no verified match", monotonic() - started)
            if url is None:
                emit(ProfileStatus(person, "no_match", platform=selected))
                continue
            self.state.remember(url, name, org)
            provider = getattr(self.engine, "last_provider", None)
            await enqueue(person, self.state, url, provider if isinstance(provider, str) else None)
        await queue.put(None)

    async def _process(self, queue, stop_event, stopped_platforms, emit, completed) -> None:
        runtimes = {}
        sessions = {}
        async with AsyncExitStack() as stack:
            while not stop_event.is_set():
                item = await queue.get()
                if item is None or stop_event.is_set():
                    return
                person, state, url = item
                platform = state.platform
                key = platform.key
                if skip := stopped_platforms.get(key):
                    emit(ProfileStatus(person, skip, url, key))
                    continue
                if key not in sessions:
                    if state.profile_key not in runtimes:
                        if self.single_browser:
                            await stack.aclose()
                            runtimes.clear()
                            sessions.clear()
                        runtimes[state.profile_key] = await stack.enter_async_context(
                            self.browser.session(state.profile_dir)
                        )
                    runtime = runtimes[state.profile_key]
                    try:
                        sessions[key] = await runtime.open_platform(
                            platform, allow_login_wait=key == self.platform.key,
                        )
                    except LoginRequiredError as exc:
                        logger.warning("%s", exc)
                        stopped_platforms[key] = "login_required"
                        emit(ProfileStatus(person, "login_required", url, key))
                        continue
                emit(ProfileStatus(person, "processing", url, key))
                try:
                    outcome = await sessions[key].process(url)
                except asyncio.CancelledError:
                    emit(ProfileStatus(person, "interrupted", url, key))
                    raise
                if outcome == "stale_profile":
                    state.forget(url)
                    outcome = "failed"
                if outcome in platform.completed_outcomes:
                    state.mark_completed(url, person.name)
                    completed.append(url)
                emit(ProfileStatus(person, outcome, url, key))
                if outcome in {"blocked", "login_required"}:
                    stopped_platforms[key] = "platform_stopped" if outcome == "blocked" else outcome

    async def run_parallel(
        self, *, stop_event: asyncio.Event | None = None,
        on_status: StatusCallback | None = None,
        discovered: list[DiscoveredProfile] | None = None,
    ) -> RunResult:
        if stop_event is None:
            stop_event = asyncio.Event()
        if stop_event.is_set():
            return RunResult(stop_reason="cancelled")
        people = await asyncio.to_thread(self.import_data) if discovered is None else []
        if stop_event.is_set():
            return RunResult(stop_reason="cancelled")
        if not (people if discovered is None else discovered):
            return RunResult()
        states = {key: self.state.for_platform(platform) for key, platform in PLATFORMS.items()}
        for state in states.values():
            state.load()
        logger.info("Loaded %d person/organization records.", len(people if discovered is None else discovered))

        def emit(event: ProfileStatus) -> None:
            logger.info("%s %s: %s (%s)", event.platform, event.status, event.person.name, event.person.organization)
            if on_status is not None:
                on_status(event)

        queue: asyncio.Queue = asyncio.Queue(maxsize=16)
        completed: list[str] = []
        stop_reason: StopReason | None = None
        stopped_platforms: dict[str, str] = {}

        tasks = [
            asyncio.create_task(self._search(people, states, queue, stop_event, stopped_platforms, emit, discovered)),
            asyncio.create_task(self._process(queue, stop_event, stopped_platforms, emit, completed)),
        ]
        workers = asyncio.gather(*tasks)
        stopper = asyncio.create_task(stop_event.wait())
        try:
            done, _ = await asyncio.wait((workers, stopper), return_when=asyncio.FIRST_COMPLETED)
            if workers in done:
                await workers
            if stop_event.is_set():
                stop_reason = "cancelled"
            elif stopped_platforms:
                stop_reason = "platform_block"
        finally:
            if not all(task.done() for task in tasks):
                stop_event.set()
            stopper.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(workers, *tasks, stopper, return_exceptions=True)
        return RunResult(tuple(completed), stop_reason, tuple(stopped_platforms))


def read_people(input_path: Path, org_name: str, skip_cols: set[str], break_name: str) -> list[Person]:
    if not input_path.is_file():
        raise FileNotFoundError(f"Spreadsheet not found: {input_path}")
    sheet = pd.read_excel(input_path)
    if sheet.empty:
        return []
    if org_name not in sheet.columns:
        raise ValueError(f"Required organization column {org_name!r} not found in {input_path}")
    people: dict[Person, None] = {}
    for _, row in sheet.iterrows():
        org = row[org_name]
        if pd.isna(org) or not str(org).strip():
            continue

        for column, value in row.items():
            if column == break_name:
                break
            if column == org_name or column in skip_cols or pd.isna(value):
                continue
            for entry in str(value).split(","):
                name = entry.partition("(")[0].strip()
                lowered = name.lower()
                if not name or lowered in {"-", "nan", "not"} or lowered.startswith("not ") or ")" in name:
                    continue
                people[Person(name, str(org).strip())] = None
    return list(people)
