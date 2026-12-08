import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path
from threading import Event

from dotenv import load_dotenv

from linkedin_follower.discovery import DEFAULT_LIMIT, CompanySearch, discover_profiles, export_discovery
from linkedin_follower.platforms import LINKEDIN, PLATFORMS, platform_choices, search_platforms


def parse_args(argv=None):
    parser = argparse.ArgumentParser(description="Find profiles and process connection or follow actions on supported platforms.")
    parser.add_argument("--platform", choices=platform_choices(), help="search platform (default: FOLLOWER_PLATFORM or linkedin)")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--input", type=Path)
    source.add_argument("--company", help="discover people at this company")
    parser.add_argument("--role", action="append", help="role keyword; repeat for more roles")
    parser.add_argument("--location")
    match_limit = parser.add_mutually_exclusive_group()
    match_limit.add_argument("--limit", type=int)
    match_limit.add_argument("--find-all", action="store_true", help="search more pages without a people limit")
    parser.add_argument("--dry-run", action="store_true", help="list and export discovery matches without opening Chrome")
    parser.add_argument("--organization-column", default="Organization")
    parser.add_argument("--skip-columns", nargs="*", default=["Phone"], metavar="COLUMN")
    parser.add_argument("--stop-column", default="Data Confidence",
                        help="stop scanning at this column; pass --stop-column= to scan all columns")
    parser.add_argument("--engines", nargs="+", metavar="ENGINE",
                        default=["yahoo", "brave", "duckduckgo"])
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
        if args.platform not in platform_choices():
            parser.error(f"unsupported FOLLOWER_PLATFORM {args.platform!r}; choose from {', '.join(platform_choices())}")
    args.company_search = None
    if args.company is not None:
        limit = None if args.find_all else DEFAULT_LIMIT if args.limit is None else args.limit
        try:
            args.company_search = CompanySearch(args.company, tuple(args.role or ()), args.location or "",
                                                limit, args.platform)
        except ValueError as exc:
            parser.error(str(exc))
    elif args.role is not None or args.location is not None or args.limit is not None or args.find_all or args.dry_run:
        parser.error("--role, --location, --limit, --find-all and --dry-run require --company.")
    args.input = args.input or Path("data/unenriched.xlsx")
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
    platform = search_platforms(args.platform)[0]

    async def run():
        try:
            search = SearchScraper(args.engines)
            matches = None
            if args.company_search is not None:
                stop = Event()
                try:
                    matches = await asyncio.to_thread(discover_profiles, search, adapter, args.company_search,
                                                      stop_check=stop.is_set)
                except asyncio.CancelledError:
                    stop.set()
                    raise
                if args.dry_run:
                    path = args.state_dir.expanduser() / "company-search.csv"
                    export_discovery(path, matches)
                    for match in matches:
                        print(f"{match.name} | {match.role} | {match.organization} | {match.url}")
                    print(f"{len(matches)} match(es) written to {path}")
                    return None
            state = RunState(args.state_dir, platform, profile_dir=args.profile_dir)
            browser = BrowserDriver(
                adapter, chrome_path=args.chrome_path, headless=args.headless,
                login_timeout=0 if args.no_login_wait or args.headless else 300,
            )
            runner = Enrichinator(
                adapter, search, browser, state, input_path=args.input, org_name=args.organization_column,
                skip_cols=args.skip_columns, break_name=args.stop_column, platform_selection=args.platform,
            )
            return await runner.run_parallel(discovered=matches)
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
    if result is None:
        return 0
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
