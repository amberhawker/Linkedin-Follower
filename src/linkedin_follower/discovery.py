import csv
from dataclasses import dataclass

from linkedin_follower.hatz import HatzProfileMatchError, HatzTransientProfileMatchError
from linkedin_follower.platforms import LINKEDIN
from linkedin_follower.run_debug import debug, progress_log

DEFAULT_LIMIT = 10
MAX_LIMIT = 50


@dataclass(frozen=True)
class CompanySearch:
    company: str
    roles: tuple[str, ...]
    location: str = ""
    limit: int = DEFAULT_LIMIT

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
        object.__setattr__(self, "company", company)
        object.__setattr__(self, "roles", roles)
        object.__setattr__(self, "location", location)


@dataclass(frozen=True)
class DiscoveredProfile:
    name: str
    organization: str
    role: str
    url: str


def discover_profiles(search, hatz, options: CompanySearch, *, stop_check=None, progress=None) -> list[DiscoveredProfile]:
    matches = {}
    searched = rejected = 0
    skips = {}
    unchecked = set()
    stopped = stop_check or (lambda: False)
    for role in options.roles:
        if stopped():
            break
        terms = (options.company, role, options.location)
        query = 'site:linkedin.com/in ' + ' '.join(
            '"' + term.replace('"', ' ') + '"' for term in terms if term
        )
        kwargs = {"stop_check": stop_check} if stop_check is not None else {}
        batches = search.iter_profile_batches(query, platform=LINKEDIN, max_results=MAX_LIMIT, **kwargs)

        def candidates():
            for batch in batches:
                progress_log("Hatz · checking up to %d candidate%s", len(batch), "" if len(batch) == 1 else "s")
                yield from batch

        for candidate in candidates():
            if stopped():
                return list(matches.values())
            url = LINKEDIN.profile_url(candidate.get("href") or "")
            if not url or url in matches:
                continue
            try:
                match = hatz.verify_company_profile(candidate, options.company, role, options.location)
            except HatzTransientProfileMatchError as exc:
                debug("Hatz · skipped %s · %s", url, exc)
                match = None
                unchecked.add((role, url))
                reason = "timed out" if "Timeout" in str(exc) else "temporarily unavailable"
                skipped = skips[reason] = skips.get(reason, 0) + 1
                if skipped == 1 or skipped % 5 == 0:
                    progress_log("Hatz %s · skipping candidate (%d skipped)", reason, skipped)
            else:
                unchecked.discard((role, url))
                rejected += not match
            if stopped():
                return list(matches.values())
            searched += 1
            if match:
                name, title = match
                matches[url] = DiscoveredProfile(name, options.company, title, url)
            if progress is not None:
                progress(searched, list(matches.values()), rejected)
            if len(matches) == options.limit:
                return list(matches.values())
    if unchecked and not matches and not stopped():
        raise HatzProfileMatchError("People search incomplete: Hatz could not verify some candidates. Try again.")
    return list(matches.values())


def export_discovery(path, matches):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("name", "organization", "role", "url"))
        for profile in matches:
            writer.writerow("'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value
                            for value in (profile.name, profile.organization, profile.role, profile.url))
