from linkedin_follower.platforms.base import Platform
from linkedin_follower.platforms.instagram import Instagram
from linkedin_follower.platforms.linkedin import LinkedIn

LINKEDIN = LinkedIn()
INSTAGRAM = Instagram()
PLATFORMS: dict[str, Platform] = {platform.key: platform for platform in (LINKEDIN, INSTAGRAM)}
