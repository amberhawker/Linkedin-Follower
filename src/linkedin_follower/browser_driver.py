import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from pydantic import BaseModel, Field
from stagehand import Stagehand

from linkedin_follower.setup import ensure_login, initial_page, open_chrome
from linkedin_follower.state import profile_url

logger = logging.getLogger(__name__)

CONNECT_INSTRUCTION = """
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


class ConnectionStatus(BaseModel):
    is_connected_or_pending: bool = Field(description="true if the profile shows Pending or 1st")
    hit_limit: bool = Field(description="true if a weekly invitation limit or email requirement appeared")


class BrowserDriver:
    def __init__(
        self, hatz, *, profile_dir: Path = Path("data/chrome_profile"),
        chrome_path: Path | None = None, headless: bool = False, login_timeout: float = 0,
    ):
        self.hatz = hatz
        self.profile_dir = profile_dir
        self.chrome_path = chrome_path
        self.headless = headless
        self.login_timeout = login_timeout

    @asynccontextmanager
    async def session(self):
        logger.info("Opening Chrome.")
        browser = await open_chrome(self.profile_dir, self.chrome_path, headless=self.headless)
        try:
            stagehand = await Stagehand.create(browser=browser, model=self.hatz.hatz_llm_generate)
            try:
                page = await initial_page(browser)
                await ensure_login(page, self.login_timeout)
                yield BrowserSession(stagehand, page)
            finally:
                await stagehand.close()
        finally:
            await browser.close()


class BrowserSession:
    def __init__(self, stagehand, page):
        self.stagehand = stagehand
        self.page = page

    async def _status(self) -> ConnectionStatus:
        result = await self.stagehand.extract(
            "Determine the connection status of this profile right now.",
            ConnectionStatus, page=self.page,
        )
        return result.data

    async def _redirect_outcome(self, url: str) -> str | None:
        current = profile_url(await self.page.url())
        if current == url:
            return None
        if current is not None:
            logger.warning("Chrome redirected to a different profile; skipping the requested profile.")
            return "stale_profile"
        logger.warning("Chrome left the profile page; check the LinkedIn session.")
        return "blocked"

    async def process(self, url: str) -> str:
        try:
            await self.page.goto(url, wait_until="domcontentloaded")
            await asyncio.sleep(2)
            if redirect_outcome := await self._redirect_outcome(url):
                return redirect_outcome
            status = await self._status()
            if status.hit_limit:
                return "blocked"
            if status.is_connected_or_pending:
                return "already_connected_or_pending"

            for _ in range(5):
                await self.stagehand.act(CONNECT_INSTRUCTION, page=self.page)
                await asyncio.sleep(2)
                if redirect_outcome := await self._redirect_outcome(url):
                    return redirect_outcome
                status = await self._status()
                if status.hit_limit:
                    return "blocked"
                if status.is_connected_or_pending:
                    return "sent_request"
        except Exception as exc:
            logger.warning("Browser could not process the current profile (%s).", type(exc).__name__)
        return "failed"
