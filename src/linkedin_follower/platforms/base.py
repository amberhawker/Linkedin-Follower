from abc import ABC, abstractmethod

from stagehand import Stagehand
from stagehand.browser_context import BrowserContext
from stagehand.page import Page


STAGEHAND_OPERATION_TIMEOUT_MS = 120_000


class Platform(ABC):
    key: str
    name: str
    login_url: str
    match_rule: str
    discovery_site: str
    action_instruction: str
    action_attempts: int
    completed_outcomes: frozenset[str]

    @abstractmethod
    def profile_url(self, url: str) -> str | None:
        """Return a canonical profile URL, or None for non-profile URLs."""

    @abstractmethod
    def search_query(self, name: str, organization: str) -> str:
        """Build a search query for a person on this platform."""

    def same_profile(self, requested: str, current: str, *, initial: bool = False) -> bool:
        """Return whether a browser redirect still represents the requested profile.

        Platforms may allow broader canonicalization only on the initial navigation redirect.
        """
        requested_url = self.profile_url(requested)
        return requested_url is not None and requested_url == self.profile_url(current)

    def is_missing_profile_redirect(self, url: str) -> bool:
        """Return whether a redirect conclusively means the requested profile is unavailable."""
        return False

    @abstractmethod
    async def is_logged_in(self, page: Page, context: BrowserContext) -> bool:
        """Check whether the current browser session is signed in."""

    @abstractmethod
    async def read_outcome(self, stagehand: Stagehand, page: Page, *, after_action: bool) -> str | None:
        """Return a terminal item outcome (including 'blocked'), or None if an action can be attempted."""
