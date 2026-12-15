import csv
from collections import deque
from dataclasses import dataclass, replace
from time import monotonic

from linkedin_follower.hatz import HatzProfileMatchError, HatzTransientProfileMatchError, merge_candidate_evidence
from linkedin_follower.platforms import ALL_PLATFORMS, LINKEDIN, platform_choices, search_platforms
from linkedin_follower.run_debug import debug, progress_log

DEFAULT_LIMIT = 10
MAX_LIMIT = 50


@dataclass(frozen=True)
class CompanySearch:
    company: str
    roles: tuple[str, ...]
    location: str = ""
    limit: int | None = DEFAULT_LIMIT
    platform: str = LINKEDIN.key

    def __post_init__(self):
        company = self.company.strip()
        roles = tuple(dict.fromkeys(role.strip() for role in self.roles if role.strip()))
        location = self.location.strip()
        if not company or not roles:
            raise ValueError("Enter a company and at least one role.")
        if len(roles) > 10 or any(len(term) > 150 for term in (company, *roles, location)):
            raise ValueError("Use up to 10 roles and 150 characters per search field.")
        if self.limit is not None and not 1 <= self.limit <= MAX_LIMIT:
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
    seed_key: str | None = None
    info: str = ""

    @property
    def person_key(self) -> str:
        return self.seed_key or f"{self.platform}:{self.url}"


def person_search_queries(platform, name: str, context: str = "") -> tuple[str, ...]:
    contextual = platform.search_query(name, context)
    bare = platform.search_query(name, "")
    return tuple(dict.fromkeys(query.strip() for query in (contextual, bare) if query.strip()))


def iter_person_profile_batches(search, platform, name: str, context: str, stopped):
    profiles = {}
    seen_rows = set()
    for query in person_search_queries(platform, name, context):
        for candidates in search.iter_profile_batches(query, stopped, platform=platform):
            changed = False
            for candidate in candidates:
                href = candidate.get("href") or ""
                key = platform.profile_url(href) or href
                row_key = (key, candidate.get("title") or "", candidate.get("body") or "")
                if row_key in seen_rows:
                    continue
                seen_rows.add(row_key)
                changed = True
                if key in profiles:
                    profiles[key] = merge_candidate_evidence(profiles[key], candidate)
                else:
                    profiles[key] = dict(candidate)
            if changed:
                yield query, list(profiles.values())


def find_person_profile(search, hatz, platform, name, organization, stopped):
    for _, candidates in iter_person_profile_batches(search, platform, name, organization, stopped):
        if stopped():
            break
        started = monotonic()
        try:
            chosen = hatz.chud_ai(candidates, name, organization, platform=platform)
        except HatzTransientProfileMatchError as exc:
            debug("Hatz · skipped %s (%s) · %s", name, organization, exc)
            continue
        if stopped():
            break
        urls = dict.fromkeys(platform.profile_url(candidate.get("href") or "") for candidate in candidates)
        url = platform.profile_url(chosen) if chosen else None
        if url not in urls:
            url = None
        for rejected in urls:
            if rejected and rejected != url:
                debug("Hatz · rejected %s · %s · %s", name, rejected, "not selected" if url else "no verified match")
        debug("Hatz · %s · %s · %.2fs", name, url or "no verified match", monotonic() - started)
        if url:
            return url
    return None


def company_candidates(search, options, role, stopped, stop_check, brave_pages):
    terms = (options.company, role, options.location)
    keywords = " ".join('"' + term.replace('"', ' ') + '"' for term in terms if term)

    def candidates(platform):
        kwargs = {"stop_check": stop_check} if stop_check is not None else {}
        if brave_pages is not None:
            kwargs["brave_pages"] = brave_pages
        batches = search.iter_profile_batches(f"site:{platform.discovery_site} {keywords}",
                                              platform=platform, max_results=None if options.limit is None else MAX_LIMIT,
                                              **kwargs)
        for batch in batches:
            progress_log("Hatz · checking up to %d candidate%s", len(batch), "" if len(batch) == 1 else "s")
            yield from batch

    pending = deque((platform, candidates(platform)) for platform in search_platforms(options.platform))
    while pending and not stopped():
        platform, stream = pending.popleft()
        if (candidate := next(stream, None)) is not None:
            pending.append((platform, stream))
            yield platform, candidate


def cross_platform_match(search, verify, platform, seed, role, stopped):
    for _, batch in iter_person_profile_batches(search, platform, seed.name, seed.organization, stopped):
        progress_log("Hatz · checking up to %d candidate%s", len(batch), "" if len(batch) == 1 else "s")
        if stopped():
            return None
        match = verify(platform, batch, seed, role)
        if match and not stopped():
            name, title, url = match
            if name.casefold() == seed.name.casefold():
                return DiscoveredProfile(name, seed.organization, title, url, platform.key, seed.person_key)
    return None


def discover_profiles(search, hatz, options: CompanySearch, *, stop_check=None, progress=None) -> list[DiscoveredProfile]:
    matches = {}
    searched = rejected = 0
    skips = {}
    unchecked = set()
    people = {}
    platforms = search_platforms(options.platform)
    stopped = stop_check or (lambda: False)
    brave_pages = {} if options.limit is None else None

    def check(key, subject, verify_candidate, count=1):
        nonlocal searched, rejected
        searched += count
        try:
            match = verify_candidate()
        except HatzTransientProfileMatchError as exc:
            debug("Hatz · skipped %s · %s", subject, exc)
            unchecked.add(key)
            reason = "timed out" if "Timeout" in str(exc) else "temporarily unavailable"
            skipped = skips[reason] = skips.get(reason, 0) + 1
            if skipped == 1 or skipped % 5 == 0:
                progress_log("Hatz %s · skipping candidate (%d skipped)", reason, skipped)
            return None
        unchecked.discard(key)
        rejected += count - bool(match)
        return match

    def verify(platform, candidate, role, url):
        key = (role, platform.key, url)
        return check(key, url, lambda: hatz.verify_company_profile(
            candidate, options.company, role, options.location, platform=platform,
        ))

    def verify_identity(platform, candidates, seed, role):
        urls = dict.fromkeys(platform.profile_url(candidate.get("href") or "") for candidate in candidates)
        key = ("identity", seed.person_key, platform.key)
        evidence = " ".join(value for value in (seed.role or role, seed.info, options.location) if value)

        def match_identity():
            chosen = hatz.chud_ai(candidates, seed.name, seed.organization, info=evidence, platform=platform)
            url = platform.profile_url(chosen or "")
            if url is not None and url in urls:
                return seed.name, seed.role or role, url
            return None

        return check(key, f"{len(candidates)} identity candidates", match_identity, count=len(candidates))

    for role in options.roles:
        if stopped():
            break
        for platform, candidate in company_candidates(search, options, role, stopped, stop_check, brave_pages):
            if stopped():
                return list(matches.values())
            url = platform.profile_url(candidate.get("href") or "")
            key = (platform.key, url)
            if not url or key in matches:
                continue
            match = verify(platform, candidate, role, url)
            if stopped():
                return list(matches.values())
            if match:
                name, title = match
                profile = DiscoveredProfile(name, options.company, title, url, platform.key)
                matches[key] = profile
                people[profile.person_key] = {platform.key: key}
            if progress is not None:
                progress(searched, list(matches.values()), rejected)
            if match and options.platform == ALL_PLATFORMS:
                for target in platforms:
                    if stopped():
                        return list(matches.values())
                    group = people[profile.person_key]
                    if target.key in group:
                        continue
                    related = cross_platform_match(search, verify_identity, target, profile, role, stopped)
                    if related:
                        related_key = (related.platform, related.url)
                        existing = matches.get(related_key)
                        if existing is None:
                            matches[related_key] = related
                            group[related.platform] = related_key
                        elif group.keys().isdisjoint(people[existing.person_key]):
                            for member in group.values():
                                matches[member] = replace(matches[member], seed_key=existing.person_key)
                            people[existing.person_key].update(people.pop(profile.person_key))
                            profile = matches[key]
                    if progress is not None:
                        progress(searched, list(matches.values()), rejected)
            if options.limit is not None and len(people) >= options.limit:
                break
        else:
            continue
        break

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
