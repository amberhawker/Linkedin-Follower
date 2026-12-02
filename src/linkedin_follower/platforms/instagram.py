import re
from typing import Literal
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, Field

from linkedin_follower.platforms.base import Platform

HOSTS = {"instagram.com", "www.instagram.com"}
NON_PROFILE_PATHS = {
    "about", "accounts", "api", "challenge", "developer", "developers", "direct", "directory",
    "emails", "explore", "graphql", "legal", "login", "notifications", "oauth", "p", "press",
    "privacy", "reel", "reels", "session", "share", "static", "stories", "terms", "tv", "web",
}


class FollowStatus(BaseModel):
    state: Literal["not_following", "following", "requested", "blocked", "unknown"] = Field(
        description=(
            "Inspect the target profile header only, except for action-blocking notices. "
            "Return blocked if Instagram shows Action Blocked, Try Again Later, or says it restricted "
            "this activity. Otherwise return requested if the header says Requested, following if the "
            'header says Following, not_following only if the header has an enabled "Follow" or "Follow Back" button, '
            "or unknown if none of these states can be verified."
        ),
    )


class Instagram(Platform):
    key = "instagram"
    name = "Instagram"
    login_url = "https://www.instagram.com/"
    match_rule = "Choose a personal Instagram profile with a single username in its URL. Never return posts, reels, stories, or non-Instagram domains."
    action_attempts = 1
    completed_outcomes = frozenset({"followed", "requested", "already_following"})
    action_instruction = """
On the current Instagram profile, click only the enabled button labeled "Follow" or "Follow Back"
in the target profile's header, once. Do not click "Following" or "Requested",
or any button for a suggested account. If Instagram displays a restriction,
"Action Blocked", or "Try Again Later", do not take any action.
"""

    def profile_url(self, url: str) -> str | None:
        try:
            parsed = urlsplit(url.strip())
        except ValueError:
            return None
        if parsed.scheme not in {"http", "https"} or parsed.netloc.lower() not in HOSTS:
            return None
        match = re.fullmatch(r"/([^/]+)/?", parsed.path)
        if match is None:
            return None
        username = unquote(match[1]).lower()
        if (
            not re.fullmatch(r"[a-z0-9_](?:[a-z0-9_.]{0,28}[a-z0-9_])?", username)
            or ".." in username
            or username in NON_PROFILE_PATHS
        ):
            return None
        return f"https://www.instagram.com/{username}/"

    def search_query(self, name: str, organization: str) -> str:
        return f"site:instagram.com {name} {organization}"

    async def is_logged_in(self, page, context) -> bool:
        parsed = urlsplit(await page.url())
        first_segment = parsed.path.strip("/").partition("/")[0].lower()
        if (
            parsed.scheme != "https"
            or parsed.netloc.lower() not in HOSTS
            or first_segment in {"accounts", "challenge", "login", "oauth"}
        ):
            return False
        cookies = await context.cookies(self.login_url)
        return any(cookie.name == "sessionid" and cookie.value for cookie in cookies)

    async def read_outcome(self, stagehand, page, *, after_action: bool) -> str | None:
        result = await stagehand.extract(
            "Determine the Instagram follow status and whether an action-blocking notice is visible.",
            FollowStatus, page=page,
        )
        state = result.data.state
        if state == "following":
            return "followed" if after_action else "already_following"
        if state in {"requested", "blocked"}:
            return state
        if state == "unknown":
            return "failed"
        return None
