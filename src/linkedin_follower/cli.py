import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

from linkedin_follower.platforms import LINKEDIN, PLATFORMS


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Find profiles and process connections or follows on LinkedIn and Instagram.")
    parser.add_argument("--platform", choices=PLATFORMS, help="target platform (default: FOLLOWER_PLATFORM or linkedin)")
    parser.add_argument("--input", type=Path, default=Path("data/unenriched.xlsx"))
    parser.add_argument("--organization-column", default="Organization")
    parser.add_argument("--skip-columns", nargs="*", default=["Phone"], metavar="COLUMN")
    parser.add_argument("--stop-column", default="Data Confidence",
                        help="stop scanning at this column; pass --stop-column= to scan all columns")
    parser.add_argument("--engines", nargs="+", metavar="ENGINE",
                        default=["brave", "duckduckgo", "google", "yandex", "yahoo"])
    parser.add_argument("--state-dir", type=Path, default=Path("data"),
                        help="directory for the URL cache, completion history, and Chrome profile")
    parser.add_argument("--chrome-path", type=Path, default=os.getenv("CHROME_PATH"),
                        help="Chrome executable; otherwise Stagehand discovers it")
    parser.add_argument("--profile-dir", type=Path, default=os.getenv("CHROME_PROFILE_DIR"),
                        help="Chrome profile directory (defaults to chrome_profile in the state directory)")
    parser.add_argument("--headless", action=argparse.BooleanOptionalAction,
                        default=os.getenv("CHROME_HEADLESS", "").lower() in {"1", "true", "yes", "on"},
                        help="run Chrome without a window; requires an already signed-in profile")
    parser.add_argument("--no-login-wait", action="store_true",
                        help="fail rather than waiting for manual login in Chrome")
    args = parser.parse_args(argv)
    if args.platform is None:
        args.platform = os.getenv("FOLLOWER_PLATFORM", LINKEDIN.key).strip().lower()
        if args.platform not in PLATFORMS:
            parser.error(f"unsupported FOLLOWER_PLATFORM {args.platform!r}; choose from {', '.join(PLATFORMS)}")
    return args


def main(argv=None) -> int:
    load_dotenv()
    argv = sys.argv[1:] if argv is None else argv
    if argv and argv[0] == "serve":
        from linkedin_follower.web import serve

        return serve(argv[1:])
    args = parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    logger = logging.getLogger(__name__)

    api_key = os.getenv("HATZ_API_KEY", "").strip()
    if not api_key:
        logger.error("Set HATZ_API_KEY in .env or the environment before running.")
        return 2

    from linkedin_follower.Enrich import Enrichinator
    from linkedin_follower.browser_driver import BrowserDriver
    from linkedin_follower.hatz import HatzAdapter
    from linkedin_follower.search_scraper import SearchScraper
    from linkedin_follower.state import RunState

    adapter = HatzAdapter(
        "https://ai.hatz.ai/v1/chat/completions", api_key, "anthropic.claude-haiku-4-5"
    )
    platform = PLATFORMS[args.platform]
    state = RunState(args.state_dir, platform, profile_dir=args.profile_dir)
    browser = BrowserDriver(
        adapter, chrome_path=args.chrome_path, headless=args.headless,
        login_timeout=0 if args.no_login_wait or args.headless else 300,
    )
    runner = Enrichinator(
        adapter, SearchScraper(args.engines), browser, state, input_path=args.input,
        org_name=args.organization_column, skip_cols=args.skip_columns, break_name=args.stop_column,
    )

    async def run():
        try:
            return await runner.run_parallel()
        finally:
            await adapter.aclose()

    try:
        result = asyncio.run(run())
    except KeyboardInterrupt:
        logger.info("Run interrupted.")
        return 130
    except (OSError, RuntimeError, ValueError) as exc:
        logger.error("%s", exc)
        return 1
    completed_count = len(result.completed_urls)
    if result.stop_reason == "platform_block":
        stopped_names = ", ".join(PLATFORMS[key].name for key in result.stopped_platforms)
        logger.warning("Run finished with %d completed profile(s); stopped early on: %s.",
                       completed_count, stopped_names or platform.name)
        return 3
    if result.stop_reason == "cancelled":
        logger.info("Run interrupted after %d completed profile(s).", completed_count)
        return 130
    logger.info("Completed %d profile(s).", completed_count)
    return 0
