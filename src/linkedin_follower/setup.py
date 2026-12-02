import asyncio
import logging
import os
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import load_dotenv
from stagehand import Stagehand, local_browser

logger = logging.getLogger(__name__)
FEED_URL = "https://www.linkedin.com/feed/"


def is_feed_url(url: str) -> bool:
    parsed = urlsplit(url)
    return (
        parsed.scheme == "https"
        and parsed.hostname in {"linkedin.com", "www.linkedin.com"}
        and parsed.path.rstrip("/") == "/feed"
    )


async def open_chrome(profile_dir: Path, chrome_path: Path | None = None, *, headless: bool = False):
    return await local_browser.launch(
        headless=headless,
        user_data_dir=str(profile_dir.expanduser().resolve()),
        executable_path=str(chrome_path.expanduser().resolve()) if chrome_path else None,
    )


async def initial_page(browser):
    return await browser.context.active_page() or await browser.context.new_page()


async def ensure_login(page, login_timeout: float = 0) -> None:
    await page.goto(FEED_URL, wait_until="domcontentloaded")
    if is_feed_url(await page.url()):
        return
    if not login_timeout:
        raise RuntimeError("LinkedIn login is required in the dedicated Chrome profile.")

    logger.info("Log in to LinkedIn in the Chrome window; the run resumes when the feed opens.")
    try:
        async with asyncio.timeout(login_timeout):
            while not is_feed_url(await page.url()):
                await asyncio.sleep(1)
            await page.goto(FEED_URL, wait_until="domcontentloaded")
            if not is_feed_url(await page.url()):
                raise RuntimeError("Could not verify the LinkedIn session. Log in and try again.")
    except TimeoutError as exc:
        raise RuntimeError("Timed out waiting for LinkedIn login.") from exc


async def launch_browser():
    load_dotenv()
    executable = os.getenv("CHROME_PATH")
    profile = Path(os.getenv("CHROME_PROFILE_DIR") or "data/chrome_profile")
    browser = await open_chrome(profile, Path(executable) if executable else None)
    try:
        stagehand = await Stagehand.create(browser=browser)
        try:
            await ensure_login(await initial_page(browser), login_timeout=300)
        finally:
            await stagehand.close()
    finally:
        await browser.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    asyncio.run(launch_browser())
