import asyncio
import logging
from collections import Counter, defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import pandas as pd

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


StatusCallback = Callable[[ProfileStatus], None]
StopReason = Literal["platform_block", "cancelled"]


@dataclass(frozen=True)
class RunResult:
    completed_urls: tuple[str, ...] = ()
    stop_reason: StopReason | None = None


class Enrichinator:
    def __init__(
        self, hatz, engine, browser, state: RunState, *,
        input_path: Path = Path("data/unenriched.xlsx"),
        org_name: str = "Organization",
        skip_cols: list[str] | None = None,
        break_name: str = "Data Confidence",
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

    def import_data(self) -> list[Person]:
        if not self.input_path.is_file():
            raise FileNotFoundError(f"Spreadsheet not found: {self.input_path}")
        sheet = pd.read_excel(self.input_path)
        if sheet.empty:
            return []
        if self.org_name not in sheet.columns:
            raise ValueError(f"Required organization column {self.org_name!r} not found in {self.input_path}")
        people: dict[Person, None] = {}
        for _, row in sheet.iterrows():
            org = row[self.org_name]
            if pd.isna(org) or not str(org).strip():
                continue

            for column, value in row.items():
                if column == self.break_name:
                    break
                if column == self.org_name or column in self.skip_cols or pd.isna(value):
                    continue
                for entry in str(value).split(","):
                    name = entry.partition("(")[0].strip()
                    lowered = name.lower()
                    if not name or lowered in {"-", "nan", "not"} or lowered.startswith("not ") or ")" in name:
                        continue
                    people[Person(name, str(org).strip())] = None
        return list(people)

    async def _search(
        self, people: list[Person], queue: asyncio.Queue,
        stop_event: asyncio.Event, emit: StatusCallback,
    ) -> None:
        counts = Counter(person.name for person in people)
        queued = set()
        for person in people:
            if stop_event.is_set():
                return
            name, org = person.name, person.organization
            emit(ProfileStatus(person, "searching"))
            url = self.state.lookup(name, org, allow_legacy=counts[name] == 1)
            if url is None:
                options = await asyncio.to_thread(
                    self.engine.search_profile, self.platform.search_query(name, org),
                    stop_event.is_set, platform=self.platform,
                )
                if stop_event.is_set():
                    return
                if options:
                    chosen = await asyncio.to_thread(self.hatz.chud_ai, options, name, org, platform=self.platform)
                    if stop_event.is_set():
                        return
                    url = self.platform.profile_url(chosen) if chosen else None
                    candidates = {self.platform.profile_url(result.get("href") or "") for result in options}
                    if url not in candidates:
                        url = None
                if url is None:
                    emit(ProfileStatus(person, "no_match"))
                    continue
                self.state.remember(url, name, org)
            if url in self.state.completed:
                emit(ProfileStatus(person, "already_completed", url))
            elif url in queued:
                emit(ProfileStatus(person, "duplicate", url))
            else:
                queued.add(url)
                emit(ProfileStatus(person, "queued", url))
                await queue.put((person, url))
        await queue.put(None)

    async def _process(self, queue, stop_event, emit, completed, mark_platform_stop) -> None:
        item = await queue.get()
        if item is None or stop_event.is_set():
            return
        async with self.browser.session() as session:
            while item is not None and not stop_event.is_set():
                person, url = item
                emit(ProfileStatus(person, "processing", url))
                try:
                    outcome = await session.process(url)
                except asyncio.CancelledError:
                    emit(ProfileStatus(person, "interrupted", url))
                    raise
                if outcome == "stale_profile":
                    self.state.forget(url)
                    outcome = "failed"
                if outcome in self.platform.completed_outcomes:
                    self.state.mark_completed(url, person.name)
                    completed.append(url)
                emit(ProfileStatus(person, outcome, url))
                if outcome == "blocked":
                    mark_platform_stop()
                    return
                item = await queue.get()

    async def run_parallel(
        self, *, stop_event: asyncio.Event | None = None,
        on_status: StatusCallback | None = None,
    ) -> RunResult:
        if stop_event is None:
            stop_event = asyncio.Event()
        if stop_event.is_set():
            return RunResult(stop_reason="cancelled")
        people = await asyncio.to_thread(self.import_data)
        if stop_event.is_set():
            return RunResult(stop_reason="cancelled")
        if not people:
            return RunResult()
        self.state.load()
        logger.info("Loaded %d person/organization records.", len(people))

        def emit(event: ProfileStatus) -> None:
            logger.info("%s: %s (%s)", event.status, event.person.name, event.person.organization)
            if on_status is not None:
                on_status(event)

        queue: asyncio.Queue = asyncio.Queue(maxsize=16)
        completed: list[str] = []
        stop_reason: StopReason | None = None

        def mark_platform_stop() -> None:
            nonlocal stop_reason
            stop_reason = "platform_block"
            stop_event.set()

        async def process() -> None:
            try:
                await self._process(queue, stop_event, emit, completed, mark_platform_stop)
            except LoginRequiredError as exc:
                logger.warning("%s", exc)
                mark_platform_stop()

        tasks = [
            asyncio.create_task(self._search(people, queue, stop_event, emit)),
            asyncio.create_task(process()),
        ]
        workers = asyncio.gather(*tasks)
        stopper = asyncio.create_task(stop_event.wait())
        try:
            done, _ = await asyncio.wait((workers, stopper), return_when=asyncio.FIRST_COMPLETED)
            if workers in done:
                await workers
            if stop_reason is None and stop_event.is_set():
                stop_reason = "cancelled"
        finally:
            if not all(task.done() for task in tasks):
                stop_event.set()
            stopper.cancel()
            for task in tasks:
                task.cancel()
            await asyncio.gather(workers, *tasks, stopper, return_exceptions=True)
        return RunResult(tuple(completed), stop_reason)
