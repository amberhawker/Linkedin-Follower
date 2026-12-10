import re
from typing import Literal
from urllib.parse import unquote, urlsplit

from pydantic import BaseModel, Field

from linkedin_follower.platforms.base import Platform, STAGEHAND_OPERATION_TIMEOUT_MS

HOSTS = {"instagram.com", "www.instagram.com"}
NON_PROFILE_PATHS = {
    "about", "accounts", "api", "challenge", "developer", "developers", "direct", "directory",
    "emails", "explore", "graphql", "legal", "login", "notifications", "oauth", "p", "press",
    "privacy", "reel", "reels", "session", "share", "static", "stories", "terms", "tv", "web",
}

FOLLOW_STATUS_INSTRUCTION = """
Read the Instagram follow state for the account in the current page URL. Use only that account's
profile-header button to determine its relationship. Ignore buttons on posts, suggested accounts,
and follower/following lists. Look elsewhere only for page-level errors or dialogs. Use clear
localized equivalents of the labels below; if the state is ambiguous, return unknown.
"""


class FollowStatus(BaseModel):
    state: Literal["not_following", "following", "requested", "blocked", "login_required", "unavailable", "unknown"] = Field(
        description=(
            'First check for a page or dialog that takes priority over a button: blocked for "Action Blocked", '
            '"Try again later", or an activity restriction; login_required for a login wall or "Log in to follow"; '
            "unavailable for a missing, deleted, or unavailable profile. Otherwise check the target header: "
            'requested for "Requested" (a pending private-account request), following for "Following" '
            '(including a "Following ▾" dropdown), or not_following only for an enabled "Follow" or "Follow Back". '
            "A private profile by itself is not unavailable. Return unknown when none of these conditions is clear."
        ),
    )


class Instagram(Platform):
    key = "instagram"
    discovery_site = "instagram.com"
    name = "Instagram"
    login_url = "https://www.instagram.com/"
    match_rule = "Choose a personal Instagram profile with a single username in its URL. Never return posts, reels, stories, or non-Instagram domains."
    action_attempts = 1
    completed_outcomes = frozenset({"followed", "requested", "already_following"})
    action_instruction = """
For the account in the current Instagram page URL, click its enabled profile-header button once
only if it says "Follow" or "Follow Back", or an unambiguous localized equivalent. This includes
private accounts: one click can send a request. Never click follow buttons on posts, suggestions,
or follower/following lists. Never click "Message", "Unfollow", "Requested", or "Following"
(including the "Following ▾" dropdown). If already following or requested, the account or button
is unclear, the page is unavailable, or you see a login wall ("Log in to follow") or an activity
restriction ("Action Blocked" or "Try again later"), do nothing. Do not dismiss those dialogs.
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
