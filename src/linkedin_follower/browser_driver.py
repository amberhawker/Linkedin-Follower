import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from stagehand import Stagehand

from linkedin_follower.platforms import LINKEDIN, Platform
from linkedin_follower.setup import ensure_login, initial_page, open_chrome

logger = logging.getLogger(__name__)

class BrowserDriver:
    def __init__(
        self, hatz, *, profile_dir: Path = Path("data/chrome_profile"),
        chrome_path: Path | None = None, headless: bool = False, login_timeout: float = 0,
        platform: Platform = LINKEDIN,
    ):
        self.hatz = hatz
        self.profile_dir = profile_dir
        self.chrome_path = chrome_path
        self.headless = headless
        self.login_timeout = login_timeout
        self.platform = platform

    @asynccontextmanager
    async def session(self):
        logger.info("Opening Chrome.")
        browser = await open_chrome(self.profile_dir, self.chrome_path, headless=self.headless)
        try:
            stagehand = await Stagehand.create(browser=browser, model=self.hatz.hatz_llm_generate)
            try:
                page = await initial_page(browser)
                await ensure_login(page, browser.context, self.platform, self.login_timeout)
                yield BrowserSession(stagehand, page, self.platform)
            finally:
                await stagehand.close()
        finally:
            await browser.close()


class BrowserSession:
    def __init__(self, stagehand, page, platform: Platform = LINKEDIN):
        self.stagehand = stagehand
        self.page = page

        self.platform = platform

    async def _redirect_outcome(self, url: str) -> str | None:
        current = self.platform.profile_url(await self.page.url())
        if current == url:
            return None
        if current is not None:
            logger.warning("Chrome redirected to a different profile; skipping the requested profile.")
            return "stale_profile"
        logger.warning("Chrome left the profile page; check the %s session.", self.platform.name)
        return "blocked"

    async def process(self, url: str) -> str:
        try:
            await self.page.goto(url, wait_until="domcontentloaded")
            await asyncio.sleep(2)
            if redirect_outcome := await self._redirect_outcome(url):
                return redirect_outcome
            if outcome := await self.platform.read_outcome(self.stagehand, self.page, after_action=False):
                return outcome

            for _ in range(self.platform.action_attempts):
                await self.stagehand.act(self.platform.action_instruction, page=self.page)
                await asyncio.sleep(2)
                if redirect_outcome := await self._redirect_outcome(url):
                    return redirect_outcome
                if outcome := await self.platform.read_outcome(self.stagehand, self.page, after_action=True):
                    return outcome
        except Exception as exc:
            logger.warning("Browser could not process the current profile (%s).", type(exc).__name__)
        return "failed"
