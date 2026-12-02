import asyncio
import logging
import os
from pathlib import Path

from dotenv import load_dotenv
from stagehand import Stagehand, local_browser

from linkedin_follower.platforms import LINKEDIN, PLATFORMS, Platform
from linkedin_follower.state import RunState

logger = logging.getLogger(__name__)


class LoginRequiredError(RuntimeError):
    pass


async def open_chrome(profile_dir: Path, chrome_path: Path | None = None, *, headless: bool = False):
    return await local_browser.launch(
        headless=headless,
        user_data_dir=str(profile_dir.expanduser().resolve()),
        executable_path=str(chrome_path.expanduser().resolve()) if chrome_path else None,
    )


async def initial_page(browser):
    return await browser.context.active_page() or await browser.context.new_page()


async def ensure_login(page, context, platform: Platform = LINKEDIN, login_timeout: float = 0) -> None:
    await page.goto(platform.login_url, wait_until="domcontentloaded")
    if await platform.is_logged_in(page, context):
        return
    if not login_timeout:
        raise LoginRequiredError(f"{platform.name} login is required in the dedicated Chrome profile.")

    logger.info("Log in to %s in the Chrome window; the run resumes after login is verified.", platform.name)
    try:
        async with asyncio.timeout(login_timeout):
            while not await platform.is_logged_in(page, context):
                await asyncio.sleep(1)
            await page.goto(platform.login_url, wait_until="domcontentloaded")
            if not await platform.is_logged_in(page, context):
                raise LoginRequiredError(f"Could not verify the {platform.name} session. Log in and try again.")
    except TimeoutError as exc:
        raise LoginRequiredError(f"Timed out waiting for {platform.name} login.") from exc


async def launch_browser():
    load_dotenv()
    key = os.getenv("FOLLOWER_PLATFORM", LINKEDIN.key).strip().lower()
    if key not in PLATFORMS:
        raise ValueError(f"Unsupported platform: {key!r}. Choose from {', '.join(PLATFORMS)}.")
    platform = PLATFORMS[key]
    executable = os.getenv("CHROME_PATH")
    profile = Path(os.getenv("CHROME_PROFILE_DIR") or RunState(Path("data"), platform).profile_dir)
    browser = await open_chrome(profile, Path(executable) if executable else None)
    try:
        stagehand = await Stagehand.create(browser=browser)
        try:
            await ensure_login(await initial_page(browser), browser.context, platform, login_timeout=300)
        finally:
            await stagehand.close()
    finally:
        await browser.close()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    asyncio.run(launch_browser())
