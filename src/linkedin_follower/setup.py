import asyncio
import logging
import math
import os
import socket
import sys
from contextlib import AsyncExitStack, asynccontextmanager
from pathlib import Path
from time import monotonic

from dotenv import load_dotenv
from stagehand import Stagehand, local_browser, timeouts
from stagehand.browser import (
    _close_chrome_process, _find_chrome_path, _local_browser_flags,
    _resolve_chrome_port, _should_disable_chromium_sandbox, _wait_for_chrome,
)
from stagehand.client_models import LocalBrowserLaunchOptions

from linkedin_follower.run_debug import debug, sink

from linkedin_follower.platforms import LINKEDIN, PLATFORMS, Platform
from linkedin_follower.state import RunState

logger = logging.getLogger(__name__)

STAGEHAND_CLOSE_TIMEOUT_SECONDS = 10
CHROME_PORT_LOCK = asyncio.Lock()
CHROME_PORT_RESERVATIONS = set()


async def reserve_chrome_port():
    async with CHROME_PORT_LOCK:
        while True:
            port = _resolve_chrome_port(None)
            if port not in CHROME_PORT_RESERVATIONS:
                CHROME_PORT_RESERVATIONS.add(port)
                return port


async def release_chrome_port(port):
    CHROME_PORT_RESERVATIONS.discard(port)


class LoginRequiredError(RuntimeError):
    pass


class BrowserStartupError(RuntimeError):
    pass


def chrome_start_timeout():
    try:
        seconds = float(os.getenv("CHROME_START_TIMEOUT") or "180")
    except ValueError:
        seconds = 0
    if not math.isfinite(seconds) or not 0 < seconds <= 3600:
        raise BrowserStartupError("Set CHROME_START_TIMEOUT to a number of seconds between 0 and 3600.")
    return seconds


def remove_stale_lock(profile: Path):
    if sys.platform not in {"linux", "darwin"}:
        return
    lock = profile / "SingletonLock"
    try:
        target = lock.readlink()
        host, _, pid = str(target).rpartition("-")
        if host != socket.gethostname() or not pid.isascii() or not pid.isdecimal() or int(pid) <= 0:
            return
        try:
            os.kill(int(pid), 0)
        except ProcessLookupError:
            if lock.readlink() == target:
                lock.unlink()
    except (OSError, OverflowError):
        return


async def read_chrome_stderr(stream):
    partial = b""
    while chunk := await stream.read(2048):
        lines = (partial + chunk).split(b"\n")
        partial = lines.pop()[-1000:]
        for line in lines:
            debug("Chromium · %s", line[:1000].decode(errors="replace"))
    if partial:
        debug("Chromium · %s", partial.decode(errors="replace"))


async def stop_stderr_reader(reader):
    reader.cancel()
    await asyncio.gather(reader, return_exceptions=True)


async def close_stagehand(stagehand):
    try:
        async with asyncio.timeout(STAGEHAND_CLOSE_TIMEOUT_SECONDS):
            await stagehand.close()
    except TimeoutError:
        logger.warning("Stagehand close timed out; continuing browser shutdown.")


def startup_log(message, *args):
    logger.info(message, *args)
    debug(message, *args)


@asynccontextmanager
async def chrome_session(profile_dir, chrome_path=None, *, headless=False, model=None):
    seconds = chrome_start_timeout()
    # Stagehand 4.1 has a second deadline inside connect() and create().
    timeouts.STAGEHAND_INIT_TIMEOUT_MS = seconds * 1000
    profile = profile_dir.expanduser().resolve()
    for attempt in (1, 2):
        phase = "process spawn"
        async with AsyncExitStack() as stack:
            started = monotonic()
            try:
                async with asyncio.timeout(seconds):
                    profile.mkdir(mode=0o700, parents=True, exist_ok=True)
                    executable = _find_chrome_path(str(chrome_path.expanduser().resolve()) if chrome_path else None)
                    options = LocalBrowserLaunchOptions(headless=headless, args=["--disable-search-engine-choice-screen"])
                    port = await reserve_chrome_port()
                    stack.push_async_callback(release_chrome_port, port)
                    flags = _local_browser_flags(options, port=port, user_data_dir=profile,
                                                 disable_sandbox=_should_disable_chromium_sandbox(options))
                    process = await asyncio.create_subprocess_exec(
                        executable, *flags, stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.PIPE if sink.get() else asyncio.subprocess.DEVNULL,
                        start_new_session=sys.platform != "win32",
                    )
                    if sink.get():
                        stack.push_async_callback(stop_stderr_reader, asyncio.create_task(read_chrome_stderr(process.stderr)))
                    stack.push_async_callback(_close_chrome_process, process)
                    startup_log("Chrome process spawned in %.2fs.", monotonic() - started)
                    phase = "CDP connection"
                    phase_started = monotonic()
                    endpoint = f"http://127.0.0.1:{port}"
                    await _wait_for_chrome(endpoint, process)
                    browser = await local_browser.connect(cdp_url=endpoint)
                    stack.push_async_callback(browser.close)
                    startup_log("Chrome CDP ready in %.2fs.", monotonic() - phase_started)
                    phase = "Stagehand initialization"
                    phase_started = monotonic()
                    stagehand = await Stagehand.create(browser=browser, model=model)
                    stack.push_async_callback(close_stagehand, stagehand)
                    startup_log("Stagehand ready in %.2fs.", monotonic() - phase_started)
            except TimeoutError as exc:
                if attempt == 2:
                    raise BrowserStartupError(f"Chrome timed out during {phase} after two attempts ({seconds:g}s each).") from exc
                await stack.aclose()
                remove_stale_lock(profile)
                logger.warning("Chrome timed out during %s after %.2fs; retrying once.", phase, monotonic() - started)
                debug("Chrome timed out during %s after %.2fs; retrying once.", phase, monotonic() - started)
                continue
            except Exception as exc:
                logger.warning("Chrome startup failed during %s (%s).", phase, type(exc).__name__)
                raise BrowserStartupError(f"Chrome could not start during {phase}. Check the worker log.") from exc
            yield browser, stagehand
            return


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
    async with chrome_session(profile, Path(executable) if executable else None) as (browser, _):
        await ensure_login(await initial_page(browser), browser.context, platform, login_timeout=300)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    asyncio.run(launch_browser())
