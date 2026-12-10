import re
from urllib.parse import quote, unquote, urlsplit

from pydantic import BaseModel, Field

from linkedin_follower.platforms.base import Platform, STAGEHAND_OPERATION_TIMEOUT_MS


class ConnectionStatus(BaseModel):
    is_connected_or_pending: bool = Field(description="true if the profile shows Pending or 1st")
    hit_limit: bool = Field(description="true if a weekly invitation limit or email requirement appeared")


class LinkedIn(Platform):
    key = "linkedin"
    discovery_site = "linkedin.com/in"
    name = "LinkedIn"
    login_url = "https://www.linkedin.com/feed/"
    match_rule = "The URL MUST be a personal LinkedIn profile containing '/in/'. Never return company pages, posts, or non-LinkedIn domains."
    action_attempts = 5
    completed_outcomes = frozenset({"sent_request", "already_connected_or_pending"})
    action_instruction = """
Goal: send a LinkedIn connection request to this profile. In priority order:
1. If an invitation modal is open, click "Send without a note" (or "Send" / "Send now").
   Do not add a note or dismiss the invitation modal.
2. If a popup demands an email address or says the weekly invitation limit was reached,
   do not take any action.
3. If the profile already shows "Pending" or "1st", do not take any action.
4. If the "More" dropdown is open, choose "Connect".
5. If the header has a "Connect" button, click it; otherwise open "More" or "...".
6. Dismiss unrelated popups only if they are in the way.
Do not click "Follow", "Message", or "Endorse".
"""

    def profile_url(self, url: str) -> str | None:
        try:
            parsed = urlsplit(url.strip())
        except ValueError:
            return None
        if parsed.scheme not in {"http", "https"} or not re.fullmatch(
            r"(?:(?:www|[a-z]{2})\.)?linkedin\.com", parsed.netloc, re.IGNORECASE
        ):
            return None
        match = re.fullmatch(r"/in/([\w.%~-]+)/?", parsed.path)
        if match is None:
            return None
        try:
            slug = unquote(match[1], errors="strict")
        except UnicodeDecodeError:
            return None
        if slug in {".", ".."} or not re.fullmatch(r"[\w.~-]+", slug):
            return None
        return f"https://www.linkedin.com/in/{quote(slug)}/"

    def search_query(self, name: str, organization: str) -> str:
        return f"linkedin {name} {organization}"

    def is_missing_profile_redirect(self, url: str) -> bool:
        try:
            parsed = urlsplit(url.strip())
        except ValueError:
            return False
        return (
            parsed.scheme in {"http", "https"}
            and re.fullmatch(r"(?:(?:www|[a-z]{2})\.)?linkedin\.com", parsed.netloc, re.IGNORECASE) is not None
            and parsed.path.rstrip("/").lower() == "/404"
        )

    async def is_logged_in(self, page, context) -> bool:
        parsed = urlsplit(await page.url())
        first_segment = parsed.path.strip("/").partition("/")[0].lower()
        if (
            parsed.scheme != "https"
            or parsed.hostname not in {"linkedin.com", "www.linkedin.com"}
            or first_segment in {"authwall", "checkpoint", "login", "signup", "uas"}
        ):
            return False
        cookies = await context.cookies(self.login_url)
        return any(cookie.name == "li_at" and cookie.value for cookie in cookies)

    async def read_outcome(self, stagehand, page, *, after_action: bool) -> str | None:
        result = await stagehand.extract(
            "Determine the connection status of this profile right now.",
            ConnectionStatus, page=page, timeout=STAGEHAND_OPERATION_TIMEOUT_MS,
        )
        if result.data.hit_limit:
            return "blocked"
        if result.data.is_connected_or_pending:
            return "sent_request" if after_action else "already_connected_or_pending"
        return None
