from linkedin_follower.platforms.base import Platform
from linkedin_follower.platforms.instagram import Instagram
from linkedin_follower.platforms.linkedin import LinkedIn

LINKEDIN = LinkedIn()
INSTAGRAM = Instagram()
PLATFORMS: dict[str, Platform] = {platform.key: platform for platform in (LINKEDIN, INSTAGRAM)}
ALL_PLATFORMS = "all"


def platform_choices() -> tuple[str, ...]:
    return (*PLATFORMS, ALL_PLATFORMS)


def search_platforms(selection: str) -> tuple[Platform, ...]:
    return tuple(PLATFORMS.values()) if selection == ALL_PLATFORMS else (PLATFORMS[selection],)
