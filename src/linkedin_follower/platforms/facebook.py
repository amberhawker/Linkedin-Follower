import re
from typing import Literal
from urllib.parse import parse_qs, unquote, urlsplit

from pydantic import BaseModel, Field

from linkedin_follower.platforms.base import Platform, STAGEHAND_OPERATION_TIMEOUT_MS

HOSTS = {"facebook.com", "www.facebook.com", "m.facebook.com", "mbasic.facebook.com", "web.facebook.com"}
NUMERIC_PROFILE_PREFIX = "https://www.facebook.com/profile.php?id="
NON_PROFILE_PATHS = {
    "about", "ads", "adsmanager", "biz", "bookmarks", "business", "careers", "checkpoint", "commerce",
    "community", "creators", "developers", "events", "facebook", "findfriends", "friends", "fundraisers",
    "gaming", "groups", "hashtag", "help", "home.php", "index.php", "login", "login.php", "logout",
    "marketplace", "memories", "messages", "mobile", "notes", "notifications", "pages", "people", "photo",
    "photo.php", "photos", "policies", "posts", "privacy", "profile.php", "reel", "reels", "saved",
    "settings", "share", "shares", "signup", "stories", "terms", "video", "videos", "watch",
}

RELATIONSHIP_STATUS_INSTRUCTION = """
Read the relationship state for the person whose Facebook profile is in the current page URL. Use only
that person's profile-header action area to determine the relationship. Ignore buttons on posts,
comments, suggested people, Pages, groups, and friend/follower lists. Look elsewhere only for page-level
errors, checkpoints, or dialogs. Use clear localized equivalents of the labels below; if the state is
ambiguous, return unknown.
"""


class RelationshipStatus(BaseModel):
    state: Literal[
        "not_connected", "friends", "following", "requested", "blocked", "login_required", "unavailable", "unknown"
    ] = Field(
        description=(
            'First check for a page or dialog that takes priority over a button: blocked for "You\'re temporarily '
            'blocked", "We limit how often", "Try again later", or another friend/follow restriction; '
            'login_required for a login wall, checkpoint, or "Log in to continue"; unavailable for a missing, '
            'deleted, or unavailable profile. Otherwise check the target header: friends for "Friends" or an '
            'unfriend menu, requested for "Friend request sent", "Requested", or "Cancel request", following '
            'for "Following" when the header does not show Friends, or not_connected only for an enabled '
            '"Add Friend", "Follow", or "Follow Back". Return unknown when none of these conditions is clear.'
        ),
    )


class Facebook(Platform):
    key = "facebook"
    discovery_site = "facebook.com"
    name = "Facebook"
    login_url = "https://www.facebook.com/"
    match_rule = "Choose a personal Facebook profile: a single-username profile, profile.php?id=<numeric id>, or /people/<name>/<numeric id>. Never return Pages, groups, posts, photos, reels, events, or non-Facebook domains."
    action_attempts = 3
    completed_outcomes = frozenset({"connected", "requested", "already_connected"})
    action_instruction = """
For the person whose Facebook profile is in the current page URL, use only that person's profile-header
action area. Click once only an enabled "Add Friend" button, or if none exists an enabled "Follow" or
"Follow Back" button, including an unambiguous localized equivalent. If the only available action is
inside the profile header's main menu, open that menu and choose only "Add Friend" or "Follow". Never
click friend or follow buttons on posts, comments, suggested people, Pages, groups, or friend/follower
lists. Never click "Message", "Friends", "Following", "Requested", "Cancel request", "Unfriend", or
"Unfollow". If the person is already a friend or followed, a request is already pending, neither action
is available, the account or button is unclear, the page is unavailable, or you see a login wall,
checkpoint, or friend/follow restriction, do nothing. Do not dismiss those dialogs.
"""

    def profile_url(self, url: str) -> str | None:
        try:
            parsed = urlsplit(url.strip())
        except ValueError:
            return None
        if parsed.scheme not in {"http", "https"} or parsed.netloc.lower() not in HOSTS:
            return None
        if re.fullmatch(r"/profile\.php/?", parsed.path):
            ids = parse_qs(parsed.query).get("id", [])
            return f"{NUMERIC_PROFILE_PREFIX}{ids[0]}" if ids and ids[0].isdigit() else None
        people = re.fullmatch(r"/people/[^/]+/(\d+)/?", parsed.path)
        if people is not None:
            return f"{NUMERIC_PROFILE_PREFIX}{people[1]}"
        match = re.fullmatch(r"/([^/]+)/?", parsed.path)
        if match is None:
            return None
        if match[1].isdigit():
            return f"{NUMERIC_PROFILE_PREFIX}{match[1]}"
        try:
            username = unquote(match[1], errors="strict").lower()
        except UnicodeDecodeError:
            return None
        if (
            not re.fullmatch(r"[a-z0-9][a-z0-9.]{0,63}", username)
            or username.endswith(".")
            or ".." in username
            or username in NON_PROFILE_PATHS
        ):
            return None
        username = username.replace(".", "")
        return f"https://www.facebook.com/{username}/"

    def same_profile(self, requested: str, current: str, *, initial: bool = False) -> bool:
        requested_url = self.profile_url(requested)
        current_url = self.profile_url(current)
        if requested_url is None:
            return False
        if requested_url == current_url:
            return True
        return (
            initial
            and requested_url.startswith(NUMERIC_PROFILE_PREFIX)
            and current_url is not None
            and not current_url.startswith(NUMERIC_PROFILE_PREFIX)
        )

    def search_query(self, name: str, organization: str) -> str:
        return f"site:facebook.com {name} {organization}"

    async def is_logged_in(self, page, context) -> bool:
        parsed = urlsplit(await page.url())
        first_segment = parsed.path.strip("/").partition("/")[0].lower()
        if (
            parsed.scheme != "https"
            or parsed.netloc.lower() not in HOSTS
            or first_segment in {"checkpoint", "login", "login.php", "signup"}
        ):
            return False
        cookies = await context.cookies(self.login_url)
        values = {cookie.name: cookie.value for cookie in cookies}
        return bool(values.get("c_user") and values.get("xs"))

    async def read_outcome(self, stagehand, page, *, after_action: bool) -> str | None:
        result = await stagehand.extract(
            RELATIONSHIP_STATUS_INSTRUCTION,
            RelationshipStatus, page=page, timeout=STAGEHAND_OPERATION_TIMEOUT_MS,
        )
        state = result.data.state
        if state in {"friends", "following"}:
            return "connected" if after_action else "already_connected"
        if state in {"requested", "blocked", "login_required"}:
            return state
        if state == "unavailable":
            return "failed"
        return None
