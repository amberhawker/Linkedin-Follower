import csv
from collections import deque
from dataclasses import dataclass
from time import monotonic

from linkedin_follower.hatz import HatzProfileMatchError, HatzTransientProfileMatchError
from linkedin_follower.platforms import ALL_PLATFORMS, LINKEDIN, platform_choices, search_platforms
from linkedin_follower.run_debug import debug, progress_log

DEFAULT_LIMIT = 10
MAX_LIMIT = 50


@dataclass(frozen=True)
class CompanySearch:
    company: str
    roles: tuple[str, ...]
    location: str = ""
    limit: int = DEFAULT_LIMIT
    platform: str = LINKEDIN.key

    def __post_init__(self):
        company = self.company.strip()
        roles = tuple(dict.fromkeys(role.strip() for role in self.roles if role.strip()))
        location = self.location.strip()
        if not company or not roles:
            raise ValueError("Enter a company and at least one role.")
        if len(roles) > 10 or any(len(term) > 150 for term in (company, *roles, location)):
            raise ValueError("Use up to 10 roles and 150 characters per search field.")
        if not 1 <= self.limit <= MAX_LIMIT:
            raise ValueError(f"Limit must be between 1 and {MAX_LIMIT}.")
        if self.platform not in platform_choices():
            raise ValueError("Choose a supported search platform.")
        object.__setattr__(self, "company", company)
        object.__setattr__(self, "roles", roles)
        object.__setattr__(self, "location", location)


@dataclass(frozen=True)
class DiscoveredProfile:
    name: str
    organization: str
    role: str
    url: str
    platform: str = LINKEDIN.key


def find_person_profile(search, hatz, platform, name, organization, stopped):
    candidates = search.search_profile(platform.search_query(name, organization), stopped, platform=platform)
    if stopped() or not candidates:
        return None
    started = monotonic()
    try:
        chosen = hatz.chud_ai(candidates, name, organization, platform=platform)
    except HatzTransientProfileMatchError as exc:
        debug("Hatz · skipped %s (%s) · %s", name, organization, exc)
        return None
    if stopped():
        return None
    urls = dict.fromkeys(platform.profile_url(candidate.get("href") or "") for candidate in candidates)
    url = platform.profile_url(chosen) if chosen else None
    if url not in urls:
        url = None
    for rejected in urls:
        if rejected and rejected != url:
            debug("Hatz · rejected %s · %s · %s", name, rejected, "not selected" if url else "no verified match")
    debug("Hatz · %s · %s · %.2fs", name, url or "no verified match", monotonic() - started)
    return url


def company_candidates(search, options, role, stopped, stop_check):
    terms = (options.company, role, options.location)
    keywords = " ".join('"' + term.replace('"', ' ') + '"' for term in terms if term)

    def candidates(platform):
        kwargs = {"stop_check": stop_check} if stop_check is not None else {}
        batches = search.iter_profile_batches(f"site:{platform.discovery_site} {keywords}",
                                              platform=platform, max_results=MAX_LIMIT, **kwargs)
        for batch in batches:
            progress_log("Hatz · checking up to %d candidate%s", len(batch), "" if len(batch) == 1 else "s")
            yield from batch

    pending = deque((platform, candidates(platform)) for platform in search_platforms(options.platform))
    while pending and not stopped():
        platform, stream = pending.popleft()
        if (candidate := next(stream, None)) is not None:
            pending.append((platform, stream))
            yield platform, candidate


def discover_profiles(search, hatz, options: CompanySearch, *, stop_check=None, progress=None) -> list[DiscoveredProfile]:
    matches = {}
    searched = rejected = 0
    skips = {}
    unchecked = set()
    people = {}
    stopped = stop_check or (lambda: False)
    for role in options.roles:
        if stopped():
            break
        for platform, candidate in company_candidates(search, options, role, stopped, stop_check):
            if stopped():
                return list(matches.values())
            url = platform.profile_url(candidate.get("href") or "")
            key = (platform.key, url)
            if not url or key in matches:
                continue
            try:
                match = hatz.verify_company_profile(candidate, options.company, role, options.location, platform=platform)
            except HatzTransientProfileMatchError as exc:
                debug("Hatz · skipped %s · %s", url, exc)
                match = None
                unchecked.add((role, key))
                reason = "timed out" if "Timeout" in str(exc) else "temporarily unavailable"
                skipped = skips[reason] = skips.get(reason, 0) + 1
                if skipped == 1 or skipped % 5 == 0:
                    progress_log("Hatz %s · skipping candidate (%d skipped)", reason, skipped)
            else:
                unchecked.discard((role, key))
                rejected += not match
            if stopped():
                return list(matches.values())
            searched += 1
            if match:
                name, title = match
                profile = DiscoveredProfile(name, options.company, title, url, platform.key)
                matches[key] = profile
                people.setdefault(name.casefold(), {})[platform.key] = profile
            if progress is not None:
                progress(searched, list(matches.values()), rejected)
            count = len(people) if options.platform == ALL_PLATFORMS else len(matches)
            if count >= options.limit:
                break
        else:
            continue
        break

    if options.platform == ALL_PLATFORMS:
        for profiles in people.values():
            seed = next(iter(profiles.values()))
            for platform in search_platforms(options.platform):
                if stopped():
                    return list(matches.values())
                if platform.key in profiles:
                    continue
                url = find_person_profile(search, hatz, platform, seed.name, seed.organization, stopped)
                key = (platform.key, url)
                if url and key not in matches:
                    matches[key] = DiscoveredProfile(seed.name, seed.organization, seed.role, url, platform.key)
                searched += 1
                if progress is not None:
                    progress(searched, list(matches.values()), rejected)
    if unchecked and not matches and not stopped():
        raise HatzProfileMatchError("People search incomplete: Hatz could not verify some candidates. Try again.")
    return list(matches.values())


def export_discovery(path, matches):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("name", "organization", "role", "url", "platform"))
        for profile in matches:
            writer.writerow("'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value
                             for value in (profile.name, profile.organization, profile.role, profile.url, profile.platform))
