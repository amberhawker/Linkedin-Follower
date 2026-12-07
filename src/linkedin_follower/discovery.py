import csv
from dataclasses import dataclass
from itertools import chain

from linkedin_follower.platforms import LINKEDIN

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


def discover_profiles(search, hatz, options: CompanySearch) -> list[DiscoveredProfile]:
    matches = {}
    for role in options.roles:
        terms = (options.company, role, options.location)
        query = 'site:linkedin.com/in ' + ' '.join(
            '"' + term.replace('"', ' ') + '"' for term in terms if term
        )
        batches = search.iter_profile_batches(query, platform=LINKEDIN, max_results=MAX_LIMIT)
        candidates = chain.from_iterable(batches)
        for candidate in candidates:
            url = LINKEDIN.profile_url(candidate.get("href") or "")
            if not url or url in matches:
                continue
            match = hatz.verify_company_profile(candidate, options.company, role, options.location)
            if match:
                name, title = match
                matches[url] = DiscoveredProfile(name, options.company, title, url)
                if len(matches) == options.limit:
                    return list(matches.values())
    return list(matches.values())


def export_discovery(path, matches):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(("name", "organization", "role", "url"))
        for profile in matches:
            writer.writerow("'" + value if value.lstrip().startswith(("=", "+", "-", "@")) else value
                            for value in (profile.name, profile.organization, profile.role, profile.url))
