from abc import ABC, abstractmethod

from stagehand import Stagehand
from stagehand.browser_context import BrowserContext
from stagehand.page import Page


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

    @abstractmethod
    async def is_logged_in(self, page: Page, context: BrowserContext) -> bool:
        """Check whether the current browser session is signed in."""

    @abstractmethod
    async def read_outcome(self, stagehand: Stagehand, page: Page, *, after_action: bool) -> str | None:
        """Return a terminal item outcome (including 'blocked'), or None if an action can be attempted."""
