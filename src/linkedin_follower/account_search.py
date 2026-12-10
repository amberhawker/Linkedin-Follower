import asyncio
from dataclasses import dataclass

from linkedin_follower.discovery import DiscoveredProfile
from linkedin_follower.hatz import HatzProfileMatchError, HatzTransientProfileMatchError
from linkedin_follower.platforms import ALL_PLATFORMS, platform_choices, search_platforms
from linkedin_follower.run_debug import debug
from linkedin_follower.search_scraper import SearchScraper

MAX_ACCOUNT_SEARCH_PEOPLE = 20
ACCOUNT_FIELD_LIMIT = 150
ACCOUNT_INFO_LIMIT = 500
ACCOUNT_SEARCH_CONCURRENCY = 4


@dataclass(frozen=True)
class AccountPerson:
    name: str
    organization: str = ""
    info: str = ""

    def __post_init__(self):
        values = tuple(value.strip() for value in (self.name, self.organization, self.info))
        if not values[0]:
            raise ValueError("Every person needs a name.")
        if any(len(value) > ACCOUNT_FIELD_LIMIT for value in values[:2]):
            raise ValueError(f"Use {ACCOUNT_FIELD_LIMIT} characters or fewer for each name and company.")
        if len(values[2]) > ACCOUNT_INFO_LIMIT:
            raise ValueError(f"Use {ACCOUNT_INFO_LIMIT} characters or fewer for each person's info.")
        object.__setattr__(self, "name", values[0])
        object.__setattr__(self, "organization", values[1])
        object.__setattr__(self, "info", values[2])

    @property
    def context(self) -> str:
        return " ".join(value for value in (self.organization, self.info) if value)


@dataclass(frozen=True)
class AccountSearch:
    people: tuple[AccountPerson, ...]
    platform: str = ALL_PLATFORMS

    def __post_init__(self):
        people = tuple(dict.fromkeys(self.people))
        if not people:
            raise ValueError("Enter at least one person.")
        if len(people) > MAX_ACCOUNT_SEARCH_PEOPLE:
            raise ValueError(f"Search up to {MAX_ACCOUNT_SEARCH_PEOPLE} people at once.")
        if self.platform not in platform_choices():
            raise ValueError("Choose a supported search platform.")
        object.__setattr__(self, "people", people)


@dataclass(frozen=True)
class AccountLookup:
    url: str | None
    searched: int
    rejected: int
    incomplete: bool = False


def find_account_profile(search, hatz, platform, person: AccountPerson, stopped) -> AccountLookup:
    query = platform.search_query(person.name, person.context)
    searched = rejected = 0
    incomplete = False
    for candidates in search.iter_profile_batches(query, stopped, platform=platform):
        if stopped():
            break
        try:
            chosen = hatz.choose_account_profile(candidates, person, platform=platform)
        except HatzTransientProfileMatchError as exc:
            incomplete = True
            debug("Hatz · skipped %s · %s", person.name, exc)
            continue
        if stopped():
            break
        urls = dict.fromkeys(platform.profile_url(candidate.get("href") or "") for candidate in candidates)
        url = platform.profile_url(chosen) if chosen else None
        if url not in urls:
            url = None
        searched += len(candidates)
        rejected += max(0, len(candidates) - bool(url))
        for rejected_url in urls:
            if rejected_url and rejected_url != url:
                debug("Hatz · rejected %s · %s · %s", person.name, rejected_url,
                      "not selected" if url else "no verified match")
        debug("Hatz · %s · %s · %s", person.name, platform.key, url or "no verified match")
        if url:
            return AccountLookup(url, searched, rejected, incomplete)
    return AccountLookup(None, searched, rejected, incomplete)


async def discover_account_profiles(
    hatz,
    options: AccountSearch,
    *,
    search_factory=SearchScraper,
    stop_check=None,
    progress=None,
    concurrency: int = ACCOUNT_SEARCH_CONCURRENCY,
) -> list[DiscoveredProfile]:
    platforms = search_platforms(options.platform)
    stopped = stop_check or (lambda: False)
    semaphore = asyncio.Semaphore(concurrency)
    progress_lock = asyncio.Lock()
    results = {}
    searched = rejected = 0
    incomplete = False

    def ordered():
        return [results[key] for key in sorted(results)]

    async def inspect(person_index, person, platform_index, platform):
        nonlocal searched, rejected, incomplete
        if stopped():
            return
        async with semaphore:
            lookup = await asyncio.to_thread(
                find_account_profile, search_factory(), hatz, platform, person, stopped,
            )
        async with progress_lock:
            searched += lookup.searched
            rejected += lookup.rejected
            incomplete = incomplete or lookup.incomplete
            if lookup.url:
                key = (person_index, platform_index)
                results[key] = DiscoveredProfile(
                    person.name, person.organization, "", lookup.url, platform.key, f"account:{person_index}",
                    info=person.info,
                )
            if progress is not None:
                progress(searched, ordered(), rejected)

    tasks = [
        asyncio.create_task(inspect(person_index, person, platform_index, platform))
        for person_index, person in enumerate(options.people)
        for platform_index, platform in enumerate(platforms)
    ]
    outcomes = await asyncio.gather(*tasks, return_exceptions=True)
    for outcome in outcomes:
        if isinstance(outcome, Exception):
            raise outcome

    matches = []
    seen = set()
    for profile in ordered():
        key = (profile.platform, profile.url)
        if key not in seen:
            seen.add(key)
            matches.append(profile)
    if incomplete and not matches and not stopped():
        raise HatzProfileMatchError("Account search incomplete: Hatz could not verify some candidates. Try again.")
    return matches
