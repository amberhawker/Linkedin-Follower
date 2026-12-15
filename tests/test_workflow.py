import asyncio
import json
import os
from contextlib import asynccontextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, Mock, patch

import pandas as pd

from linkedin_follower.Enrich import Enrichinator, Person, RunResult
from linkedin_follower.browser_driver import BrowserSession
from linkedin_follower.cli import main, parse_args
from linkedin_follower.discovery import DiscoveredProfile
from linkedin_follower.hatz import HatzTransientProfileMatchError
from linkedin_follower.platforms import FACEBOOK, INSTAGRAM, LINKEDIN, TWITTER
from linkedin_follower.platforms.base import STAGEHAND_OPERATION_TIMEOUT_MS
from linkedin_follower.platforms.facebook import RelationshipStatus
from linkedin_follower.platforms.instagram import FollowStatus
from linkedin_follower.platforms.linkedin import ConnectionStatus
from linkedin_follower.platforms.twitter import FollowStatus as TwitterFollowStatus
from linkedin_follower.run_debug import sink
from linkedin_follower.search_scraper import SearchScraper
from linkedin_follower.setup import BrowserStartupError, LoginRequiredError, chrome_session, ensure_login, remove_stale_lock
from linkedin_follower.state import RunState

TODD = "https://www.linkedin.com/in/todd/"
AMBER = "https://www.linkedin.com/in/amber/"
INSTAGRAM_TODD = "https://www.instagram.com/todd/"
TWITTER_TODD = "https://x.com/todd/"
FACEBOOK_TODD = "https://www.facebook.com/todd/"
FACEBOOK_NUMERIC_TODD = "https://www.facebook.com/profile.php?id=123456"
FEED_URL = LINKEDIN.login_url
profile_url = LINKEDIN.profile_url


class TestChromeStartup(IsolatedAsyncioTestCase):
    async def test_timeout_cleans_up_before_retry_and_reuses_the_profile(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        browser = SimpleNamespace(close=AsyncMock())
        stagehand = SimpleNamespace(close=AsyncMock())
        calls = Mock()
        calls.spawn = AsyncMock(side_effect=["first", "second"])
        calls.ready = AsyncMock(side_effect=[TimeoutError, None])
        calls.close = AsyncMock()
        with patch.dict(os.environ, {"CHROME_START_TIMEOUT": "181"}), \
             patch("linkedin_follower.setup.timeouts.STAGEHAND_INIT_TIMEOUT_MS", 60000), \
             patch("linkedin_follower.setup._find_chrome_path", return_value="chrome"), \
             patch("linkedin_follower.setup.asyncio.create_subprocess_exec", calls.spawn), \
             patch("linkedin_follower.setup._wait_for_chrome", calls.ready), \
             patch("linkedin_follower.setup._close_chrome_process", calls.close), \
             patch("linkedin_follower.setup.remove_stale_lock", calls.unlock), \
             patch("linkedin_follower.setup.local_browser.connect", AsyncMock(return_value=browser)), \
             patch("linkedin_follower.setup.Stagehand.create", AsyncMock(return_value=stagehand)):
            with self.assertLogs("linkedin_follower.setup", level="INFO") as logs:
                async with chrome_session(profile) as initialized:
                    self.assertEqual(initialized, (browser, stagehand))
                    self.assertEqual([call[0] for call in calls.mock_calls], [
                        "spawn", "ready", "close", "unlock", "spawn", "ready",
                    ])
                    self.assertIn(f"--user-data-dir={profile}", calls.spawn.call_args.args)
                    self.assertIn("--no-first-run", calls.spawn.call_args.args)
        self.assertEqual(calls.close.await_count, 2)
        browser.close.assert_awaited_once()
        stagehand.close.assert_awaited_once()
        self.assertTrue(any("Stagehand ready" in line for line in logs.output))

    async def test_concurrent_chrome_sessions_reserve_distinct_ports(self):
        first_profile = Path(self.enterContext(TemporaryDirectory()))
        second_profile = Path(self.enterContext(TemporaryDirectory()))
        browser = SimpleNamespace(close=AsyncMock())
        stagehand = SimpleNamespace(close=AsyncMock())
        starts = []
        release = asyncio.Event()
        port_selections = iter([8321, 8321, 8322])

        async def spawn(*args, **kwargs):
            starts.append(args)
            if len(starts) == 1:
                await release.wait()
            return Mock()

        async def session(profile):
            async with chrome_session(profile):
                pass

        with patch("linkedin_follower.setup._find_chrome_path", return_value="chrome"), \
             patch("linkedin_follower.setup._resolve_chrome_port", lambda requested: next(port_selections)), \
             patch("linkedin_follower.setup.asyncio.create_subprocess_exec", spawn), \
             patch("linkedin_follower.setup._wait_for_chrome", AsyncMock()), \
             patch("linkedin_follower.setup._close_chrome_process", AsyncMock()), \
             patch("linkedin_follower.setup.local_browser.connect", AsyncMock(return_value=browser)), \
             patch("linkedin_follower.setup.Stagehand.create", AsyncMock(return_value=stagehand)):
            first = asyncio.create_task(session(first_profile))
            second = asyncio.create_task(session(second_profile))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.assertEqual(len(starts), 2)
            release.set()
            await asyncio.gather(first, second)
        ports = [
            int(next(arg.rsplit("=", 1)[1] for arg in args if arg.startswith("--remote-debugging-port=")))
            for args in starts
        ]
        self.assertEqual(sorted(ports), [8321, 8322])

    async def test_stagehand_close_timeout_still_closes_the_browser(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        browser = SimpleNamespace(close=AsyncMock())

        async def hang_close():
            await asyncio.Event().wait()

        stagehand = SimpleNamespace(close=hang_close)
        with patch.dict(os.environ, {"CHROME_START_TIMEOUT": "181"}), \
             patch("linkedin_follower.setup.STAGEHAND_CLOSE_TIMEOUT_SECONDS", 0.01), \
             patch("linkedin_follower.setup._find_chrome_path", return_value="chrome"), \
             patch("linkedin_follower.setup.asyncio.create_subprocess_exec", AsyncMock(return_value=Mock())), \
             patch("linkedin_follower.setup._wait_for_chrome", AsyncMock()), \
             patch("linkedin_follower.setup._close_chrome_process", AsyncMock()) as close_process, \
             patch("linkedin_follower.setup.local_browser.connect", AsyncMock(return_value=browser)), \
             patch("linkedin_follower.setup.Stagehand.create", AsyncMock(return_value=stagehand)):
            with self.assertLogs("linkedin_follower.setup", level="WARNING") as logs:
                async with chrome_session(profile):
                    pass
        browser.close.assert_awaited_once()
        close_process.assert_awaited_once()
        self.assertTrue(any("Stagehand close timed out" in line for line in logs.output))

    async def test_two_timeouts_report_the_startup_phase(self):
        path = Path(self.enterContext(TemporaryDirectory()))
        with patch("linkedin_follower.setup.timeouts.STAGEHAND_INIT_TIMEOUT_MS", 60000), \
             patch("linkedin_follower.setup._find_chrome_path", return_value="chrome"), \
             patch("linkedin_follower.setup.asyncio.create_subprocess_exec", AsyncMock()), \
             patch("linkedin_follower.setup._wait_for_chrome", AsyncMock(side_effect=TimeoutError)), \
             patch("linkedin_follower.setup._close_chrome_process", AsyncMock()) as close:
            with self.assertRaisesRegex(BrowserStartupError, "CDP connection after two attempts"):
                async with chrome_session(path):
                    self.fail("The browser should not be yielded")
        self.assertEqual(close.await_count, 2)

    def test_stale_lock_cleanup_only_removes_dead_local_pid(self):
        path = Path(self.enterContext(TemporaryDirectory()))
        lock = path / "SingletonLock"
        lock.symlink_to("local-42")
        with patch("linkedin_follower.setup.sys.platform", "linux"), \
             patch("linkedin_follower.setup.socket.gethostname", return_value="local"), \
             patch("linkedin_follower.setup.os.kill") as check:
            remove_stale_lock(path)
            self.assertTrue(lock.is_symlink())
            check.side_effect = ProcessLookupError
            remove_stale_lock(path)
            self.assertFalse(lock.is_symlink())
            lock.symlink_to("other-42")
            remove_stale_lock(path)
            self.assertTrue(lock.is_symlink())


class TestProfiles(TestCase):
    def test_url_identity(self):
        self.assertEqual(profile_url("http://ca.linkedin.com/in/todd?trk=test#anchor"), TODD)
        for url in ("https://fake.test/linkedin.com/in/todd", "https://linkedin.com.fake.test/in/todd",
                    "https://linkedin.com@fake.test/in/todd", "https://linkedin.com/in/todd/more"):
            self.assertIsNone(profile_url(url))

    def test_profile_url_canonicalizes_percent_encoding(self):
        expected = "https://www.linkedin.com/in/t%C3%B6dd/"
        self.assertEqual(profile_url("https://www.linkedin.com/in/tödd"), expected)
        self.assertEqual(profile_url("https://www.linkedin.com/in/%74%c3%b6dd/"), expected)
        for slug in ("todd%2fother", "%2e%2e", "%ff", "todd%zz"):
            self.assertIsNone(profile_url(f"https://www.linkedin.com/in/{slug}/"))

    def test_legacy_and_new_state(self):
        with TemporaryDirectory() as directory:
            state = RunState(Path(directory))
            state.directory.mkdir()
            state.cache_path.write_text(json.dumps({TODD: "Todd", AMBER: "Amber"}), encoding="utf-8")
            (state.directory / "suceedlist.csv").write_text("Todd\nAmber\nAmber-Todd\n", encoding="utf-8")
            other_amber = "https://www.linkedin.com/in/amber-at-other-org/"
            unmatched = "https://www.linkedin.com/in/amber-todd-at-new-org/"
            state.load()
            self.assertEqual(state.completed, {TODD, AMBER})
            state.remember(other_amber, "Amber", "New Org")
            state.remember(unmatched, "Amber-Todd", "New Org")
            state.mark_completed(other_amber, "Amber")
            state.load()
            self.assertEqual(state.completed, {TODD, other_amber})
            self.assertEqual(state.lookup("Amber", "New Org"), other_amber)
            self.assertIsNone(state.lookup("Amber", "Unrelated Org"))
            self.assertIsNone(state.lookup("Todd", "Old Org"))
            state.remember(TODD, "Todd", "")
            self.assertIsNone(state.lookup("Todd", ""))

    def test_workbook_columns(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "input.xlsx"
            pd.DataFrame(
                {"Company": ["Data Ops"], "Team": ["Todd Nott-Amber (lead), Todd Nott-Amber"],
                 "Ignore": ["ignored"], "End": ["ended"], "Later": ["not read"]}
            ).to_excel(path, index=False)
            runner = Enrichinator(None, None, None, RunState(path.parent), input_path=path,
                                  org_name="Company", skip_cols=["Ignore"], break_name="End")
            self.assertEqual(runner.import_data(), [Person("Todd Nott-Amber", "Data Ops")])

    def test_stop_column_accepts_inline_empty_value(self):
        self.assertEqual(parse_args(["--stop-column=", "--engines", "brave"]).stop_column, "")

    def test_platform_cli_overrides_environment(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(parse_args([]).platform, "linkedin")
        with patch.dict(os.environ, {"FOLLOWER_PLATFORM": "instagram"}):
            self.assertEqual(parse_args([]).platform, "instagram")
            self.assertEqual(parse_args(["--platform", "linkedin"]).platform, "linkedin")

    def test_instagram_profile_urls(self):
        self.assertEqual(INSTAGRAM.profile_url("http://instagram.com/Todd?igsh=123"), INSTAGRAM_TODD)
        for url in (
            "https://www.instagram.com/", "https://www.instagram.com/accounts/login/",
            "https://www.instagram.com/explore/", "https://www.instagram.com/p/PostId/",
            "https://www.instagram.com/reel/ReelId/", "https://www.instagram.com/stories/todd/",
            "https://www.instagram.com/todd/followers/", "https://instagram.com/todd%2Fbob/",
            "https://instagram.com.fake.test/todd/", "https://fake.test/instagram.com/todd/",
        ):
            self.assertIsNone(INSTAGRAM.profile_url(url))
        self.assertIsNone(INSTAGRAM.profile_url(TODD))

    def test_twitter_profile_urls(self):
        self.assertEqual(TWITTER.profile_url("http://twitter.com/Todd?ref=test"), TWITTER_TODD)
        self.assertEqual(TWITTER.profile_url("https://mobile.x.com/todd/"), TWITTER_TODD)
        for url in (
            "https://x.com/", "https://x.com/home", "https://x.com/login", "https://x.com/i/flow/login",
            "https://x.com/todd/status/123", "https://x.com/todd/followers", "https://x.com/search?q=todd",
            "https://x.com/this_name_is_too_long", "https://x.com/todd%2Fbob/",
            "https://x.com.fake.test/todd/", "https://fake.test/x.com/todd/",
        ):
            self.assertIsNone(TWITTER.profile_url(url))
        self.assertIsNone(TWITTER.profile_url(TODD))

    def test_facebook_profile_urls(self):
        self.assertEqual(FACEBOOK.profile_url("http://facebook.com/Todd?ref=test"), FACEBOOK_TODD)
        self.assertEqual(FACEBOOK.profile_url("https://m.facebook.com/todd/"), FACEBOOK_TODD)
        dotted = "https://www.facebook.com/todd.example/"
        undotted = "https://www.facebook.com/toddexample/"
        self.assertEqual(FACEBOOK.profile_url(dotted), undotted)
        self.assertEqual(FACEBOOK.profile_url(undotted), undotted)
        for url in (
            "https://www.facebook.com/profile.php?id=123456&sk=about",
            "https://www.facebook.com/people/Todd-Example/123456/",
            "https://www.facebook.com/123456/",
        ):
            self.assertEqual(FACEBOOK.profile_url(url), FACEBOOK_NUMERIC_TODD)
        for url in (
            "https://www.facebook.com/", "https://www.facebook.com/login/", "https://www.facebook.com/groups/acme/",
            "https://www.facebook.com/pages/acme/", "https://www.facebook.com/todd/posts/123",
            "https://www.facebook.com/photo.php?fbid=123", "https://www.facebook.com/reel/123",
            "https://www.facebook.com/profile.php?name=todd", "https://www.facebook.com/people/todd/not-an-id/",
            "https://www.facebook.com/todd..example/", "https://www.facebook.com/todd./",
            "https://facebook.com.fake.test/todd/", "https://fake.test/facebook.com/todd/",
        ):
            self.assertIsNone(FACEBOOK.profile_url(url))
        self.assertIsNone(FACEBOOK.profile_url(TODD))

    def test_platform_state_isolated_and_legacy_cache_not_resurrected(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "urlcache.json").write_text(json.dumps({TODD: "Todd"}), encoding="utf-8")
            (root / "suceedlist.csv").write_text("Todd\n", encoding="utf-8")
            linkedin = RunState(root, LINKEDIN)
            instagram = RunState(root, INSTAGRAM)
            linkedin.load()
            instagram.load()
            self.assertEqual(linkedin.completed, {TODD})
            self.assertEqual(linkedin.profile_dir, root / "chrome_profile")
            self.assertEqual(instagram.profile_dir, root / "instagram" / "chrome_profile")
            self.assertEqual(instagram.completed, set())
            self.assertEqual(instagram.cache, {})
            instagram.remember(INSTAGRAM_TODD, "Todd", "Data Ops")
            instagram.mark_completed(INSTAGRAM_TODD, "Todd")
            linkedin.forget(TODD)
            linkedin.load()
            instagram.load()
            self.assertEqual(linkedin.cache, {})
            self.assertEqual(instagram.completed, {INSTAGRAM_TODD})

    def test_search_uses_requested_backends(self):
        search = SearchScraper(["brave", "duckduckgo"])
        search.engine = Mock()
        search.engine.text.side_effect = [[{"href": "https://unrelated.test/"}], [{"href": TODD}]]
        search._wait = Mock(return_value=False)
        self.assertEqual(search.search_profile("todd"), [{"href": TODD}])
        self.assertEqual([call.kwargs["backend"] for call in search.engine.text.call_args_list],
                         ["brave", "duckduckgo"])

    def test_completion_isolated_by_profile_path_even_with_same_basename(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            first = RunState(root, INSTAGRAM, profile_dir=root / "first" / "chrome")
            second = RunState(root, INSTAGRAM, profile_dir=root / "second" / "chrome")
            default = RunState(root, INSTAGRAM)
            first.remember(INSTAGRAM_TODD, "Todd", "Data Ops")
            first.mark_completed(INSTAGRAM_TODD, "Todd")
            (default.directory / "succeedlist.csv").write_text(f"Todd,{INSTAGRAM_TODD}\n", encoding="utf-8")
            first.load()
            second.load()
            default.load()
            self.assertEqual(first.completed, {INSTAGRAM_TODD})
            self.assertEqual(second.completed, set())
            self.assertEqual(second.lookup("Todd", "Data Ops"), INSTAGRAM_TODD)
            self.assertEqual(default.completed, {INSTAGRAM_TODD})
            self.assertNotEqual(first.csv_path, second.csv_path)

    def test_upgrading_shared_cache_keeps_legacy_completion_in_default_account(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "urlcache.json").write_text(json.dumps({TODD: "Todd"}), encoding="utf-8")
            (root / "suceedlist.csv").write_text("Todd\n", encoding="utf-8")
            alternate = RunState(root, profile_dir=root / "alternate")
            alternate.load()
            alternate.remember(TODD, "Todd", "Data Ops")
            alternate.load()
            self.assertEqual(alternate.completed, set())
            default = RunState(root)
            default.load()
            self.assertEqual(default.completed, {TODD})
            self.assertEqual(default.lookup("Todd", "Data Ops"), TODD)


class TestPlatformLogin(IsolatedAsyncioTestCase):
    async def login_state(self, url, cookies):
        page = SimpleNamespace(url=AsyncMock(return_value=url))
        context = SimpleNamespace(cookies=AsyncMock(return_value=cookies))
        state = await LINKEDIN.is_logged_in(page, context)
        return state, context

    async def test_linkedin_login_uses_the_session_cookie_outside_the_feed(self):
        session = SimpleNamespace(name="li_at", value="session")
        for url in (
            FEED_URL, TODD, "https://www.linkedin.com/feed/following/",
            "https://www.linkedin.com/", "https://linkedin.com/in/todd/",
        ):
            with self.subTest(url=url):
                state, context = await self.login_state(url, [session])
                self.assertTrue(state)
                context.cookies.assert_awaited_once_with(LINKEDIN.login_url)

    async def test_linkedin_login_rejects_missing_sessions_and_auth_pages(self):
        session = SimpleNamespace(name="li_at", value="session")
        for url, cookies in (
            (FEED_URL, []),
            (FEED_URL, [SimpleNamespace(name="li_at", value="")]),
            ("https://www.linkedin.com/uas/login", [session]),
            ("https://www.linkedin.com/checkpoint/challenge", [session]),
            ("https://www.linkedin.com/authwall", [session]),
            ("https://example.com/feed/", [session]),
        ):
            with self.subTest(url=url, cookies=cookies):
                state, _ = await self.login_state(url, cookies)
                self.assertFalse(state)


class TestCLI(TestCase):
    def test_exit_distinguishes_platform_stop_from_finished_spreadsheet(self):
        for result, expected in (
            (RunResult((TODD,)), 0),
            (RunResult((TODD,), "platform_block"), 3),
            (RunResult((TODD,), "cancelled"), 130),
        ):
            with self.subTest(result=result), patch.dict(os.environ, {"HATZ_API_KEY": "test"}), patch(
                "linkedin_follower.hatz.HatzAdapter", return_value=Mock(aclose=AsyncMock())
            ), patch.object(Enrichinator, "run_parallel", return_value=result):
                self.assertEqual(main(["--platform", "linkedin"]), expected)


class TestWorkflow(IsolatedAsyncioTestCase):
    def runner(self, directory, process, people=None):
        @asynccontextmanager
        async def browser_session(profile_dir):
            try:
                yield Mock(open_platform=self.open_platform)
            finally:
                self.closed = True

        state = RunState(Path(directory))
        state.remember(TODD, "Todd", "Data Ops")
        runner = Enrichinator(
            Mock(), Mock(), Mock(session=Mock(side_effect=browser_session)), state
        )
        runner.import_data = Mock(return_value=people or [Person("Todd", "Data Ops")])
        self.closed = False
        self.open_platform = AsyncMock(return_value=Mock(process=process))
        return runner

    async def test_process_and_resume_by_profile_url(self):
        with TemporaryDirectory() as directory:
            process = AsyncMock(return_value="sent_request")
            runner = self.runner(directory, process)
            statuses = []
            self.assertEqual(await runner.run_parallel(on_status=statuses.append), RunResult((TODD,)))
            self.assertEqual([status.status for status in statuses],
                             ["queued", "processing", "sent_request"])
            self.open_platform.assert_awaited_once_with(LINKEDIN, allow_login_wait=True)
            self.assertTrue(self.closed)
            self.assertEqual(await runner.run_parallel(on_status=statuses.append), RunResult())
            process.assert_awaited_once_with(TODD)
            self.assertEqual(statuses[-1].status, "already_completed")

    async def test_workbook_continues_after_transient_hatz_error(self):
        with TemporaryDirectory() as directory:
            runner = self.runner(directory, AsyncMock(return_value="sent_request"),
                                 [Person("First", "Sales"), Person("Amber", "Sales")])

            def batches(query, stop_check=None, *, platform, **kwargs):
                if query == LINKEDIN.search_query("First", "Sales"):
                    return [[{"href": TODD}]]
                if query == LINKEDIN.search_query("Amber", "Sales"):
                    return [[{"href": AMBER}]]
                return []

            runner.engine.iter_profile_batches.side_effect = batches
            runner.hatz.chud_ai.side_effect = [HatzTransientProfileMatchError("ReadTimeout"), AMBER]
            diagnostics, statuses = [], []
            token = sink.set(diagnostics.append)
            try:
                result = await runner.run_parallel(on_status=statuses.append)
            finally:
                sink.reset(token)
            self.assertEqual(result, RunResult((AMBER,)))
            self.assertEqual([event.status for event in statuses if event.person.name == "First"],
                             ["searching", "no_match"])
            self.assertIn("Hatz · skipped First (Sales) · ReadTimeout", diagnostics)

    async def test_discovered_profiles_use_verified_urls_and_completion(self):
        with TemporaryDirectory() as directory:
            process = AsyncMock(return_value="sent_request")
            runner = self.runner(directory, process)
            matches = [DiscoveredProfile("Amber", "Sales", "Recruiter", AMBER)]
            self.assertEqual(await runner.run_parallel(discovered=matches), RunResult((AMBER,)))
            self.assertEqual(await runner.run_parallel(discovered=matches), RunResult())
            process.assert_awaited_once_with(AMBER)
            runner.import_data.assert_not_called()
            runner.engine.iter_profile_batches.assert_not_called()

    async def test_all_workbook_searches_and_caches_each_platform_independently(self):
        with TemporaryDirectory() as directory:
            runner = self.runner(directory, AsyncMock(), [Person("First", "Sales")])
            runner.platform_selection = "all"
            urls = (TODD, INSTAGRAM_TODD, TWITTER_TODD, FACEBOOK_TODD)
            runner.engine.iter_profile_batches.side_effect = [
                [[{"href": url}]] for url in urls
            ]
            runner.hatz.chud_ai.side_effect = list(urls)
            self.open_platform.side_effect = [
                Mock(process=AsyncMock(return_value=outcome))
                for outcome in ("sent_request", "already_following", "followed", "connected")
            ]
            self.assertEqual(await runner.run_parallel(), RunResult(urls))
            platforms = (LINKEDIN, INSTAGRAM, TWITTER, FACEBOOK)
            self.assertEqual([call.kwargs["platform"] for call in runner.engine.iter_profile_batches.call_args_list],
                             list(platforms))
            for platform, url in zip(platforms, urls):
                state = runner.state.for_platform(platform)
                state.load()
                self.assertEqual(state.lookup("First", "Sales"), url)
                self.assertIn(url, state.completed)
            self.assertEqual(await runner.run_parallel(), RunResult())
            self.assertEqual(runner.engine.iter_profile_batches.call_count, 4)

    async def test_workbook_url_opens_on_its_own_platform_in_single_and_all_modes(self):
        platforms = (
            (INSTAGRAM, INSTAGRAM_TODD, "already_following"),
            (TWITTER, TWITTER_TODD, "followed"),
            (FACEBOOK, FACEBOOK_TODD, "connected"),
        )
        for selection in ("linkedin", "all"):
            for platform, url, outcome in platforms:
                with self.subTest(selection=selection, platform=platform.key), TemporaryDirectory() as directory:
                    process = AsyncMock(return_value=outcome)
                    runner = self.runner(directory, process)
                    runner.platform_selection = selection
                    path = Path(directory) / "urls.xlsx"
                    pd.DataFrame({"Organization": ["Acme"], "Profiles": [url]}).to_excel(path, index=False)
                    runner.input_path = path
                    runner.import_data = lambda: Enrichinator.import_data(runner)
                    self.assertEqual(await runner.run_parallel(), RunResult((url,)))
                    process.assert_awaited_once_with(url)
                    self.open_platform.assert_awaited_once_with(platform, allow_login_wait=selection == "all")
                    runner.engine.iter_profile_batches.assert_not_called()

    async def test_single_browser_closes_a_profile_before_opening_another(self):
        with TemporaryDirectory() as directory:
            active = set()
            opened = []

            @asynccontextmanager
            async def browser_session(profile_dir):
                self.assertFalse(active)
                active.add(profile_dir)
                opened.append(profile_dir)
                try:
                    yield Mock(open_platform=AsyncMock(return_value=Mock(process=AsyncMock(return_value="failed"))))
                finally:
                    active.remove(profile_dir)

            runner = self.runner(directory, AsyncMock(), [
                Person("Todd", "Data Ops"), Person("Amber", "Sales"),
            ])
            runner.single_browser = True
            runner.browser.session = browser_session
            instagram = runner.state.for_platform(INSTAGRAM)
            instagram.remember(INSTAGRAM_TODD, "Todd", "Data Ops")
            runner.state.remember(AMBER, "Amber", "Sales")
            await runner.run_parallel()
            self.assertEqual(opened, [runner.state.profile_dir, instagram.profile_dir, runner.state.profile_dir])
            self.assertFalse(active)

    async def test_rediscovered_legacy_profile_stays_completed_after_cache_upgrade(self):
        with TemporaryDirectory() as directory:
            process = AsyncMock(return_value="sent_request")
            runner = self.runner(directory, process)
            runner.state.cache_path.write_text(json.dumps({TODD: "Todd"}), encoding="utf-8")
            (Path(directory) / "suceedlist.csv").write_text("Todd\n", encoding="utf-8")
            runner.engine.iter_profile_batches.return_value = [[{"href": TODD}]]
            runner.hatz.chud_ai.return_value = TODD

            statuses = []
            await runner.run_parallel(on_status=statuses.append)
            self.assertEqual([event.status for event in statuses], ["searching", "already_completed"])
            statuses.clear()
            await runner.run_parallel(on_status=statuses.append)
            self.assertEqual([event.status for event in statuses], ["already_completed"])
            runner.engine.iter_profile_batches.assert_called_once()
            process.assert_not_awaited()

    async def test_discovery_name_change_preserves_legacy_completion_for_the_same_url(self):
        with TemporaryDirectory() as directory:
            process = AsyncMock(return_value="sent_request")
            runner = self.runner(directory, process)
            runner.state.cache_path.write_text(json.dumps({TODD: "Todd"}), encoding="utf-8")
            (Path(directory) / "suceedlist.csv").write_text("Todd\n", encoding="utf-8")
            matches = [DiscoveredProfile("Todd Amber", "Data Ops", "Recruiter", TODD)]

            for _ in range(2):
                statuses = []
                await runner.run_parallel(discovered=matches, on_status=statuses.append)
                self.assertEqual([event.status for event in statuses], ["already_completed"])
            self.assertEqual(runner.state.lookup("Todd Amber", "Data Ops"), TODD)
            process.assert_not_awaited()

    async def test_legacy_completion_does_not_transfer_to_a_different_url(self):
        with TemporaryDirectory() as directory:
            process = AsyncMock(return_value="sent_request")
            runner = self.runner(directory, process)
            runner.state.cache_path.write_text(json.dumps({TODD: "Todd"}), encoding="utf-8")
            (Path(directory) / "suceedlist.csv").write_text("Todd\n", encoding="utf-8")
            other_todd = "https://www.linkedin.com/in/todd-at-data-ops/"
            runner.engine.iter_profile_batches.return_value = [[{"href": other_todd}]]
            runner.hatz.chud_ai.return_value = other_todd

            self.assertEqual(await runner.run_parallel(), RunResult((other_todd,)))
            process.assert_awaited_once_with(other_todd)

    async def test_read_only_default_history_does_not_abort_alternate_run(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            process = AsyncMock(return_value="sent_request")
            runner = self.runner(directory, process)
            default = runner.state
            default.cache_path.write_text(json.dumps({TODD: "Todd"}), encoding="utf-8")
            (root / "suceedlist.csv").write_text("Todd\n", encoding="utf-8")
            runner.state = RunState(root, profile_dir=root / "alternate")
            runner.engine.iter_profile_batches.return_value = [[{"href": TODD}]]
            runner.hatz.chud_ai.return_value = TODD
            open_file = Path.open

            def open_with_read_only_history(path, mode="r", *args, **kwargs):
                if path == default.csv_path and mode == "a":
                    raise PermissionError("Default history is read-only")
                return open_file(path, mode, *args, **kwargs)

            with patch.object(Path, "open", open_with_read_only_history):
                with self.assertLogs("linkedin_follower.state", level="WARNING"):
                    self.assertEqual(await runner.run_parallel(), RunResult((TODD,)))
            process.assert_awaited_once_with(TODD)
            default.load()
            self.assertEqual(default.completed, {TODD})
            self.assertIsNone(default.lookup("Todd", "Data Ops"))

    async def test_stop_cancels_active_item_and_closes_browser(self):
        entered = asyncio.Event()
        stop = asyncio.Event()

        async def process(url):
            entered.set()
            await asyncio.Event().wait()

        with TemporaryDirectory() as directory:
            runner = self.runner(directory, process)
            statuses = []
            task = asyncio.create_task(runner.run_parallel(stop_event=stop, on_status=statuses.append))
            await asyncio.wait_for(entered.wait(), timeout=2)
            stop.set()
            self.assertEqual(await asyncio.wait_for(task, timeout=2), RunResult(stop_reason="cancelled"))
            self.assertTrue(self.closed)
            self.assertEqual(statuses[-1].status, "interrupted")

    async def test_stop_wakes_browser_waiting_on_queue(self):
        stop = asyncio.Event()
        searching = asyncio.Event()
        processed = asyncio.Event()
        loop = asyncio.get_running_loop()

        def search(query, stopped, *, platform):
            from time import sleep

            loop.call_soon_threadsafe(searching.set)
            while not stopped():
                sleep(0.01)
            return []

        async def process(url):
            processed.set()
            return "sent_request"

        with TemporaryDirectory() as directory:
            runner = self.runner(directory, process, [Person("Todd", "Data Ops"), Person("Amber", "Sales")])
            runner.engine.iter_profile_batches.side_effect = search
            task = asyncio.create_task(runner.run_parallel(stop_event=stop))
            await asyncio.wait_for(searching.wait(), timeout=2)
            await asyncio.wait_for(processed.wait(), timeout=2)
            stop.set()
            self.assertEqual(await asyncio.wait_for(task, timeout=2), RunResult((TODD,), "cancelled"))
            self.assertTrue(self.closed)

    async def test_platform_block_returns_partial_completions(self):
        with TemporaryDirectory() as directory:
            process = AsyncMock(side_effect=["sent_request", "blocked"])
            runner = self.runner(directory, process, [Person("Todd", "Data Ops"), Person("Amber", "Sales")])
            runner.state.remember(AMBER, "Amber", "Sales")
            self.assertEqual(await runner.run_parallel(), RunResult((TODD,), "platform_block", ("linkedin",)))
            self.assertTrue(self.closed)
            runner.state.load()
            self.assertEqual(runner.state.completed, {TODD})

    async def test_sign_in_requirement_reports_platform_stop(self):
        with TemporaryDirectory() as directory:
            process = AsyncMock()
            runner = self.runner(directory, process)
            self.open_platform.side_effect = LoginRequiredError("LinkedIn login is required.")
            self.assertEqual(await runner.run_parallel(), RunResult((), "platform_block", ("linkedin",)))
            process.assert_not_awaited()

    async def test_blocked_platform_does_not_stop_cached_items_for_other_platform(self):
        with TemporaryDirectory() as directory:
            process = AsyncMock(side_effect=["blocked", "followed"])
            runner = self.runner(directory, process, [Person("Todd", "Data Ops"), Person("Amber", "Sales")])
            profile = Path(directory) / "shared-profile"
            runner.state = RunState(Path(directory), LINKEDIN, profile_dir=profile)
            runner.state.load()
            runner.state.remember(AMBER, "Amber", "Sales")
            instagram = runner.state.for_platform(INSTAGRAM)
            instagram.remember(INSTAGRAM_TODD, "Todd", "Data Ops")
            statuses = []
            result = await runner.run_parallel(on_status=statuses.append)
            self.assertEqual(result, RunResult((INSTAGRAM_TODD,), "platform_block", ("linkedin",)))
            runner.browser.session.assert_called_once_with(profile)
            self.assertEqual([call.args[0] for call in process.await_args_list], [TODD, INSTAGRAM_TODD])
            self.assertTrue(any(event.status == "platform_stopped" and event.url == AMBER for event in statuses))
            instagram.load()
            self.assertEqual(instagram.completed, {INSTAGRAM_TODD})

    async def test_secondary_login_skip_and_search_only_selected_platform(self):
        with TemporaryDirectory() as directory:
            process = AsyncMock(return_value="sent_request")
            runner = self.runner(directory, process, [Person("Amber", "Sales")])
            instagram = runner.state.for_platform(INSTAGRAM)
            instagram.remember(INSTAGRAM_TODD, "Amber", "Sales")
            self.open_platform.side_effect = [
                LoginRequiredError("Instagram login is required."),
                Mock(process=process),
            ]
            runner.engine.iter_profile_batches.return_value = [[{"href": AMBER}]]
            runner.hatz.chud_ai.return_value = AMBER
            statuses = []
            result = await runner.run_parallel(on_status=statuses.append)
            self.assertEqual(result, RunResult((AMBER,), "platform_block", ("instagram",)))
            self.assertEqual([call.kwargs["allow_login_wait"] for call in self.open_platform.await_args_list],
                             [False, True])
            self.assertTrue(any(event.status == "login_required" and event.platform == "instagram"
                                for event in statuses))
            self.assertEqual(runner.engine.iter_profile_batches.call_count, 1)
            self.assertEqual(runner.engine.iter_profile_batches.call_args.args[0], "linkedin Amber Sales")
            self.assertIs(runner.engine.iter_profile_batches.call_args.kwargs["platform"], LINKEDIN)

    async def test_instagram_search_skips_linkedin_namesakes(self):
        with TemporaryDirectory() as directory:
            process = AsyncMock()
            runner = self.runner(directory, process, [Person("Todd", "Data Ops"), Person("Amber", "Sales")])
            linkedin = runner.state
            linkedin.cache_path.write_text(json.dumps({
                TODD: "Todd",
                AMBER: {"name": "Amber", "organization": "Other Org"},
            }), encoding="utf-8")
            runner.state = linkedin.for_platform(INSTAGRAM)
            runner.platform = INSTAGRAM
            runner.engine.iter_profile_batches.return_value = []

            self.assertEqual(await runner.run_parallel(), RunResult())
            calls = runner.engine.iter_profile_batches.call_args_list
            self.assertEqual([call.args[0] for call in calls], [
                INSTAGRAM.search_query("Todd", "Data Ops"),
                INSTAGRAM.search_query("Todd", "").strip(),
                INSTAGRAM.search_query("Amber", "Sales"),
                INSTAGRAM.search_query("Amber", "").strip(),
            ])
            self.assertEqual([call.kwargs["platform"] for call in calls], [INSTAGRAM] * 4)
            self.open_platform.assert_not_awaited()
            process.assert_not_awaited()

    async def test_login_checks_session_not_presence_of_profile_dir(self):
        page = AsyncMock()
        context = AsyncMock()
        context.cookies.return_value = [SimpleNamespace(name="li_at", value="session")]
        page.url.return_value = "https://www.linkedin.com/login"
        with self.assertRaisesRegex(RuntimeError, "login is required"):
            await ensure_login(page, context)
        page.url.return_value = FEED_URL
        await ensure_login(page, context)
        page.goto.assert_awaited_with(FEED_URL, wait_until="domcontentloaded")

    async def test_already_pending_does_not_click(self):
        page = AsyncMock()
        page.url.return_value = TODD
        stagehand = AsyncMock()
        stagehand.extract.return_value = Mock(data=ConnectionStatus(is_connected_or_pending=True, hit_limit=False))
        with patch("linkedin_follower.browser_driver.asyncio.sleep", new_callable=AsyncMock):
            self.assertEqual(await BrowserSession(stagehand, page).process(TODD), "already_connected_or_pending")
        stagehand.act.assert_not_awaited()

    async def test_profile_inference_and_actions_use_timeouts(self):
        page, stagehand = AsyncMock(), AsyncMock()
        page.url.return_value = TODD
        stagehand.extract.side_effect = [
            Mock(data=ConnectionStatus(is_connected_or_pending=False, hit_limit=False)),
            Mock(data=ConnectionStatus(is_connected_or_pending=True, hit_limit=False)),
        ]
        with patch("linkedin_follower.browser_driver.asyncio.sleep", new_callable=AsyncMock):
            self.assertEqual(await BrowserSession(stagehand, page).process(TODD), "sent_request")
        stagehand.act.assert_awaited_once_with(
            LINKEDIN.action_instruction, page=page, timeout=STAGEHAND_OPERATION_TIMEOUT_MS,
        )
        self.assertEqual(
            [call.kwargs["timeout"] for call in stagehand.extract.await_args_list],
            [STAGEHAND_OPERATION_TIMEOUT_MS] * 2,
        )

    async def test_stagehand_timeout_marks_the_profile_failed(self):
        page, stagehand = AsyncMock(), AsyncMock()
        page.url.return_value = TODD
        stagehand.extract.side_effect = TimeoutError
        with patch("linkedin_follower.browser_driver.asyncio.sleep", new_callable=AsyncMock):
            self.assertEqual(await BrowserSession(stagehand, page).process(TODD), "failed")
        stagehand.act.assert_not_awaited()

    async def test_instagram_login_requires_session_and_rejects_checkpoint(self):
        page, context = AsyncMock(), AsyncMock()
        page.url.return_value = INSTAGRAM.login_url
        context.cookies.return_value = []
        with self.assertRaisesRegex(RuntimeError, "Instagram login is required"):
            await ensure_login(page, context, INSTAGRAM)
        context.cookies.return_value = [SimpleNamespace(name="sessionid", value="unused")]
        await ensure_login(page, context, INSTAGRAM)
        page.url.return_value = "https://www.instagram.com/challenge/"
        with self.assertRaisesRegex(RuntimeError, "Instagram login is required"):
            await ensure_login(page, context, INSTAGRAM)

    async def test_twitter_login_requires_auth_cookie_and_rejects_login_flow(self):
        page, context = AsyncMock(), AsyncMock()
        page.url.return_value = TWITTER.login_url
        context.cookies.return_value = []
        with self.assertRaisesRegex(RuntimeError, "Twitter login is required"):
            await ensure_login(page, context, TWITTER)
        context.cookies.return_value = [SimpleNamespace(name="auth_token", value="token")]
        await ensure_login(page, context, TWITTER)
        page.url.return_value = "https://x.com/i/flow/login"
        with self.assertRaisesRegex(RuntimeError, "Twitter login is required"):
            await ensure_login(page, context, TWITTER)

    async def test_facebook_login_requires_session_cookies_and_rejects_checkpoint(self):
        page, context = AsyncMock(), AsyncMock()
        page.url.return_value = FACEBOOK.login_url
        context.cookies.return_value = [SimpleNamespace(name="c_user", value="123")]
        with self.assertRaisesRegex(RuntimeError, "Facebook login is required"):
            await ensure_login(page, context, FACEBOOK)
        context.cookies.return_value = [
            SimpleNamespace(name="c_user", value="123"), SimpleNamespace(name="xs", value="session"),
        ]
        await ensure_login(page, context, FACEBOOK)
        page.url.return_value = "https://www.facebook.com/checkpoint/"
        with self.assertRaisesRegex(RuntimeError, "Facebook login is required"):
            await ensure_login(page, context, FACEBOOK)

    async def test_instagram_follow_outcomes(self):
        cases = [
            (["not_following", "following"], "followed", 1),
            (["not_following", "requested"], "requested", 1),
            (["following"], "already_following", 0),
            (["requested"], "requested", 0),
            (["blocked"], "blocked", 0),
            (["not_following", "blocked"], "blocked", 1),
            (["login_required"], "login_required", 0),
            (["not_following", "login_required"], "login_required", 1),
            (["unavailable"], "failed", 0),
            (["not_following", "unavailable"], "failed", 1),
            (["unknown"], "failed", 0),
            (["not_following", "not_following"], "failed", 1),
        ]
        for states, expected, actions in cases:
            with self.subTest(states=states):
                page, stagehand = AsyncMock(), AsyncMock()
                page.url.return_value = INSTAGRAM_TODD
                stagehand.extract.side_effect = [Mock(data=FollowStatus(state=state)) for state in states]
                with patch("linkedin_follower.browser_driver.asyncio.sleep", new_callable=AsyncMock):
                    self.assertEqual(await BrowserSession(stagehand, page, INSTAGRAM).process(INSTAGRAM_TODD),
                                     expected)
                self.assertEqual(stagehand.act.await_count, actions)
                if actions:
                    stagehand.act.assert_awaited_once_with(
                        INSTAGRAM.action_instruction, page=page, timeout=STAGEHAND_OPERATION_TIMEOUT_MS,
                    )

    async def test_instagram_follows_back(self):
        page, stagehand = AsyncMock(), AsyncMock()
        page.url.return_value = INSTAGRAM_TODD
        label = "Follow Back"

        async def extract(instruction, schema, *, page, timeout):
            description = schema.model_fields["state"].description
            state = "following" if label == "Following" else (
                "not_following" if '"Follow Back"' in description else "unknown"
            )
            return Mock(data=schema(state=state))

        async def act(instruction, *, page, timeout):
            nonlocal label
            self.assertIn('"Follow Back"', instruction)
            label = "Following"

        stagehand.extract.side_effect = extract
        stagehand.act.side_effect = act
        with patch("linkedin_follower.browser_driver.asyncio.sleep", new_callable=AsyncMock):
            self.assertEqual(await BrowserSession(stagehand, page, INSTAGRAM).process(INSTAGRAM_TODD), "followed")
        stagehand.act.assert_awaited_once()

    async def test_twitter_follow_outcomes(self):
        cases = [
            (["not_following", "following"], "followed", 1),
            (["not_following", "requested"], "requested", 1),
            (["following"], "already_following", 0),
            (["requested"], "requested", 0),
            (["blocked"], "blocked", 0),
            (["not_following", "blocked"], "blocked", 1),
            (["login_required"], "login_required", 0),
            (["unavailable"], "failed", 0),
            (["unknown"], "failed", 0),
            (["not_following", "not_following"], "failed", 1),
        ]
        for states, expected, actions in cases:
            with self.subTest(states=states):
                page, stagehand = AsyncMock(), AsyncMock()
                page.url.return_value = TWITTER_TODD
                stagehand.extract.side_effect = [Mock(data=TwitterFollowStatus(state=state)) for state in states]
                with patch("linkedin_follower.browser_driver.asyncio.sleep", new_callable=AsyncMock):
                    self.assertEqual(await BrowserSession(stagehand, page, TWITTER).process(TWITTER_TODD), expected)
                self.assertEqual(stagehand.act.await_count, actions)
                if actions:
                    stagehand.act.assert_awaited_once_with(
                        TWITTER.action_instruction, page=page, timeout=STAGEHAND_OPERATION_TIMEOUT_MS,
                    )

    async def test_facebook_relationship_outcomes(self):
        cases = [
            (["not_connected", "friends"], "connected", 1),
            (["not_connected", "following"], "connected", 1),
            (["not_connected", "requested"], "requested", 1),
            (["friends"], "already_connected", 0),
            (["following"], "already_connected", 0),
            (["requested"], "requested", 0),
            (["blocked"], "blocked", 0),
            (["not_connected", "blocked"], "blocked", 1),
            (["login_required"], "login_required", 0),
            (["unavailable"], "failed", 0),
            (["unknown", "unknown", "friends"], "connected", 2),
            (["unknown", "unknown", "unknown", "unknown"], "failed", 3),
            (["not_connected", "not_connected", "not_connected", "not_connected"], "failed", 3),
        ]
        for states, expected, actions in cases:
            with self.subTest(states=states):
                page, stagehand = AsyncMock(), AsyncMock()
                page.url.return_value = FACEBOOK_TODD
                stagehand.extract.side_effect = [Mock(data=RelationshipStatus(state=state)) for state in states]
                with patch("linkedin_follower.browser_driver.asyncio.sleep", new_callable=AsyncMock):
                    self.assertEqual(await BrowserSession(stagehand, page, FACEBOOK).process(FACEBOOK_TODD), expected)
                self.assertEqual(stagehand.act.await_count, actions)
                if actions == 1:
                    stagehand.act.assert_awaited_once_with(
                        FACEBOOK.action_instruction, page=page, timeout=STAGEHAND_OPERATION_TIMEOUT_MS,
                    )

    async def test_facebook_numeric_profile_initial_redirect_to_username_is_accepted(self):
        page = AsyncMock()
        page.url.return_value = FACEBOOK_TODD
        session = BrowserSession(AsyncMock(), page, FACEBOOK)
        self.assertEqual(await session._check_redirect(FACEBOOK_NUMERIC_TODD, initial=True), (None, FACEBOOK_TODD))
        self.assertEqual(await session._check_redirect(FACEBOOK_TODD), (None, FACEBOOK_TODD))
        self.assertEqual(await session._check_redirect(FACEBOOK_NUMERIC_TODD), ("stale_profile", FACEBOOK_TODD))
        page.url.return_value = "https://www.facebook.com/other/"
        self.assertEqual(await session._check_redirect(FACEBOOK_TODD), ("stale_profile", "https://www.facebook.com/other/"))

    async def test_facebook_numeric_profile_locks_to_the_initial_redirect_target(self):
        page, stagehand = AsyncMock(), AsyncMock()
        other = "https://www.facebook.com/other/"
        page.url.side_effect = [FACEBOOK_TODD, other]
        stagehand.extract.side_effect = [
            Mock(data=RelationshipStatus(state="not_connected")),
            Mock(data=RelationshipStatus(state="friends")),
        ]
        with patch("linkedin_follower.browser_driver.asyncio.sleep", new_callable=AsyncMock):
            outcome = await BrowserSession(stagehand, page, FACEBOOK).process(FACEBOOK_NUMERIC_TODD)
        self.assertEqual(outcome, "stale_profile")
        stagehand.act.assert_awaited_once()
        self.assertEqual(stagehand.extract.await_count, 1)

    async def test_instagram_workflow_uses_platform_search_and_persists_success(self):
        with TemporaryDirectory() as directory:
            state = RunState(Path(directory), INSTAGRAM)
            scraper = SearchScraper(["brave"])
            scraper.engine = Mock()
            scraper.engine.text.return_value = [{"href": TODD}, {"href": INSTAGRAM_TODD}]
            scraper._wait = Mock(return_value=False)
            hatz = Mock()
            hatz.chud_ai.return_value = "https://instagram.com/Todd"
            process = AsyncMock(return_value="requested")

            @asynccontextmanager
            async def session(profile_dir):
                yield Mock(open_platform=AsyncMock(return_value=Mock(process=process)))

            runner = Enrichinator(hatz, scraper, Mock(session=session), state)
            runner.import_data = Mock(return_value=[Person("Todd", "Data Ops")])
            self.assertEqual(await runner.run_parallel(), RunResult((INSTAGRAM_TODD,)))
            scraper.engine.text.assert_called_once_with("site:instagram.com Todd Data Ops", max_results=5,
                                                         backend="brave")
            hatz.chud_ai.assert_called_once_with([{"href": INSTAGRAM_TODD}], "Todd", "Data Ops",
                                                 platform=INSTAGRAM)
            state.load()
            self.assertEqual(state.completed, {INSTAGRAM_TODD})

    async def test_redirect_to_different_profile_clears_cache_and_continues(self):
        page = AsyncMock()
        page.url.side_effect = [AMBER, AMBER]
        stagehand = AsyncMock()
        stagehand.extract.return_value = Mock(data=ConnectionStatus(is_connected_or_pending=True, hit_limit=False))
        browser = BrowserSession(stagehand, page)
        with TemporaryDirectory() as directory:
            runner = self.runner(directory, browser.process, [Person("Todd", "Data Ops"), Person("Amber", "Sales")])
            runner.state.remember(AMBER, "Amber", "Sales")
            statuses = []
            with patch("linkedin_follower.browser_driver.asyncio.sleep", new_callable=AsyncMock):
                self.assertEqual(await runner.run_parallel(on_status=statuses.append), RunResult((AMBER,)))
            runner.state.load()
            self.assertIsNone(runner.state.lookup("Todd", "Data Ops"))
            self.assertEqual(runner.state.lookup("Amber", "Sales"), AMBER)
            self.assertEqual([(status.url, status.status) for status in statuses if status.status in
                              {"failed", "already_connected_or_pending"}],
                             [(TODD, "failed"), (AMBER, "already_connected_or_pending")])
            stagehand.act.assert_not_awaited()

    async def test_linkedin_404_clears_cache_and_continues(self):
        page = AsyncMock()
        page.url.side_effect = ["https://www.linkedin.com/404/", AMBER]
        stagehand = AsyncMock()
        stagehand.extract.return_value = Mock(data=ConnectionStatus(is_connected_or_pending=True, hit_limit=False))
        browser = BrowserSession(stagehand, page)
        with TemporaryDirectory() as directory:
            runner = self.runner(directory, browser.process, [Person("Todd", "Data Ops"), Person("Amber", "Sales")])
            runner.state.remember(AMBER, "Amber", "Sales")
            statuses = []
            with patch("linkedin_follower.browser_driver.asyncio.sleep", new_callable=AsyncMock):
                self.assertEqual(await runner.run_parallel(on_status=statuses.append), RunResult((AMBER,)))
            runner.state.load()
            self.assertIsNone(runner.state.lookup("Todd", "Data Ops"))
            self.assertEqual(runner.state.lookup("Amber", "Sales"), AMBER)
            self.assertEqual([(status.url, status.status) for status in statuses if status.status in
                              {"failed", "already_connected_or_pending"}],
                             [(TODD, "failed"), (AMBER, "already_connected_or_pending")])
            stagehand.extract.assert_awaited_once()
            stagehand.act.assert_not_awaited()

    async def test_redirect_to_login_remains_blocked(self):
        page = AsyncMock()
        page.url.return_value = "https://www.linkedin.com/login"
        stagehand = AsyncMock()
        with patch("linkedin_follower.browser_driver.asyncio.sleep", new_callable=AsyncMock):
            self.assertEqual(await BrowserSession(stagehand, page).process(TODD), "blocked")
        stagehand.act.assert_not_awaited()
