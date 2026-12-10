import re
from typing import Literal
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, Field

from linkedin_follower.platforms.base import Platform, STAGEHAND_OPERATION_TIMEOUT_MS

HOSTS = {"x.com", "www.x.com", "mobile.x.com", "twitter.com", "www.twitter.com", "mobile.twitter.com"}
NON_PROFILE_PATHS = {
    "about", "ads", "analytics", "bookmarks", "communities", "compose", "connect_people", "download",
    "explore", "followers", "followers_you_follow", "following", "hashtag", "help", "home", "i", "intent",
    "jobs", "lists", "login", "logout", "messages", "monetization", "notifications", "oauth", "premium",
    "privacy", "search", "settings", "share", "signup", "spaces", "support", "terms", "tweet", "twitter",
    "verify", "x",
}

FOLLOW_STATUS_INSTRUCTION = """
Read the follow state for the account whose Twitter profile is in the current page URL. Use only
that account's profile-header button to determine its relationship. Ignore follow buttons on posts,
replies, suggestions, and follower/following lists. Look elsewhere only for page-level errors or
dialogs. Use clear localized equivalents of the labels below; if the state is ambiguous, return unknown.
"""


class FollowStatus(BaseModel):
    state: Literal["not_following", "following", "requested", "blocked", "login_required", "unavailable", "unknown"] = Field(
        description=(
            'First check for a page or dialog that takes priority over a button: blocked for an action, follow, '
            'or rate limit, or "Try again later"; login_required for a login wall or "Log in"; '
            "unavailable for a suspended, missing, or unavailable account. Otherwise check the target header: "
            'requested for "Requested" (a pending protected-account request), following for "Following", '
            'or not_following only for an enabled "Follow" or "Follow Back". Return unknown when none of '
            "these conditions is clear."
        ),
    )


class Twitter(Platform):
    key = "twitter"
    discovery_site = "x.com"
    name = "Twitter"
    login_url = "https://x.com/home"
    match_rule = "Choose a personal Twitter profile with a single username in its URL. Never return posts, statuses, replies, lists, communities, or non-Twitter domains."
    action_attempts = 1
    completed_outcomes = frozenset({"followed", "requested", "already_following"})
    action_instruction = """
For the account whose Twitter profile is in the current page URL, click its enabled profile-header
button once only if it says "Follow" or "Follow Back", or an unambiguous localized equivalent. This
includes protected accounts: one click can send a follow request. Never click follow buttons on posts,
replies, suggestions, or follower/following lists. Never click "Following", "Requested", "Message",
or any menu item that can unfollow. If already following or requested, the account or button is unclear,
the page is unavailable, or you see a login wall or an action/rate limit, do nothing. Do not dismiss
those dialogs.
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
        try:
            username = unquote(match[1], errors="strict").lower()
        except UnicodeDecodeError:
            return None
        if not re.fullmatch(r"[a-z0-9_]{1,15}", username) or username in NON_PROFILE_PATHS:
            return None
        return f"https://x.com/{username}/"

    def search_query(self, name: str, organization: str) -> str:
        return f"site:x.com {name} {organization}"

    async def is_logged_in(self, page, context) -> bool:
        parsed = urlsplit(await page.url())
        first_segment = parsed.path.strip("/").partition("/")[0].lower()
        if (
            parsed.scheme != "https"
            or parsed.netloc.lower() not in HOSTS
            or first_segment in {"i", "login", "oauth", "signup"}
        ):
            return False
        cookies = await context.cookies(self.login_url)
        return any(cookie.name == "auth_token" and cookie.value for cookie in cookies)

    async def read_outcome(self, stagehand, page, *, after_action: bool) -> str | None:
        result = await stagehand.extract(
            FOLLOW_STATUS_INSTRUCTION,
            FollowStatus, page=page, timeout=STAGEHAND_OPERATION_TIMEOUT_MS,
        )
        state = result.data.state
        if state == "following":
            return "followed" if after_action else "already_following"
        if state in {"requested", "blocked", "login_required"}:
            return state
        if state in {"unknown", "unavailable"}:
            return "failed"
        return None
