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
        self, hatz, *, chrome_path: Path | None = None, headless: bool = False, login_timeout: float = 0,
    ):
        self.hatz = hatz
        self.chrome_path = chrome_path
        self.headless = headless
        self.login_timeout = login_timeout

    @asynccontextmanager
    async def session(self, profile_dir: Path):
        logger.info("Opening Chrome.")
        browser = await open_chrome(profile_dir, self.chrome_path, headless=self.headless)
        try:
            stagehand = await Stagehand.create(browser=browser, model=self.hatz.hatz_llm_generate)
            try:
                yield BrowserRuntime(browser, stagehand, self.login_timeout)
            finally:
                await stagehand.close()
        finally:
            await browser.close()


class BrowserRuntime:
    def __init__(self, browser, stagehand, login_timeout: float):
        self.browser = browser
        self.stagehand = stagehand
        self.login_timeout = login_timeout
        self.opened_tab = False

    async def open_platform(self, platform: Platform, *, allow_login_wait: bool):
        context = self.browser.context
        page = await context.new_page() if self.opened_tab else await initial_page(self.browser)
        self.opened_tab = True
        await ensure_login(page, context, platform, self.login_timeout if allow_login_wait else 0)
        return BrowserSession(self.stagehand, page, platform)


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
