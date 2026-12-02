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
from linkedin_follower.platforms import INSTAGRAM, LINKEDIN
from linkedin_follower.platforms.instagram import FollowStatus
from linkedin_follower.platforms.linkedin import ConnectionStatus
from linkedin_follower.search_scraper import SearchScraper
from linkedin_follower.setup import LoginRequiredError, ensure_login
from linkedin_follower.state import RunState

ALICE = "https://www.linkedin.com/in/alice/"
SAM = "https://www.linkedin.com/in/sam/"
INSTAGRAM_ALICE = "https://www.instagram.com/alice/"
FEED_URL = LINKEDIN.login_url
profile_url = LINKEDIN.profile_url


class TestProfiles(TestCase):
    def test_url_identity(self):
        self.assertEqual(profile_url("http://ca.linkedin.com/in/alice?trk=test#anchor"), ALICE)
        for url in ("https://fake.test/linkedin.com/in/alice", "https://linkedin.com.fake.test/in/alice",
                    "https://linkedin.com@fake.test/in/alice", "https://linkedin.com/in/alice/more"):
            self.assertIsNone(profile_url(url))

    def test_profile_url_canonicalizes_percent_encoding(self):
        expected = "https://www.linkedin.com/in/jos%C3%A9/"
        self.assertEqual(profile_url("https://www.linkedin.com/in/josé"), expected)
        self.assertEqual(profile_url("https://www.linkedin.com/in/%6Aos%c3%a9/"), expected)
        for slug in ("jose%2fother", "%2e%2e", "%ff", "jose%zz"):
            self.assertIsNone(profile_url(f"https://www.linkedin.com/in/{slug}/"))

    def test_legacy_and_new_state(self):
        with TemporaryDirectory() as directory:
            state = RunState(Path(directory))
            state.directory.mkdir()
            state.cache_path.write_text(json.dumps({ALICE: "Alice", SAM: "Sam"}), encoding="utf-8")
            (state.directory / "suceedlist.csv").write_text("Alice\nSam\nPat\n", encoding="utf-8")
            other_sam = "https://www.linkedin.com/in/sam-at-other-org/"
            pat = "https://www.linkedin.com/in/pat-at-new-org/"
            state.load()
            self.assertEqual(state.completed, {ALICE, SAM})
            state.remember(other_sam, "Sam", "New Org")
            state.remember(pat, "Pat", "New Org")
            state.mark_completed(other_sam, "Sam")
            state.load()
            self.assertEqual(state.completed, {ALICE, other_sam})
            self.assertEqual(state.lookup("Sam", "New Org"), other_sam)
            self.assertIsNone(state.lookup("Sam", "Unrelated Org", allow_legacy=True))
            self.assertEqual(state.lookup("Alice", "Old Org", allow_legacy=True), ALICE)

    def test_workbook_columns(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "input.xlsx"
            pd.DataFrame(
                {"Company": ["Data Ops"], "Team": ["Anne-Marie Nott (lead), Anne-Marie Nott"],
                 "Ignore": ["ignored"], "End": ["ended"], "Later": ["not read"]}
            ).to_excel(path, index=False)
            runner = Enrichinator(None, None, None, RunState(path.parent), input_path=path,
                                  org_name="Company", skip_cols=["Ignore"], break_name="End")
            self.assertEqual(runner.import_data(), [Person("Anne-Marie Nott", "Data Ops")])

    def test_stop_column_accepts_inline_empty_value(self):
        self.assertEqual(parse_args(["--stop-column=", "--engines", "brave"]).stop_column, "")

    def test_platform_cli_overrides_environment(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(parse_args([]).platform, "linkedin")
        with patch.dict(os.environ, {"FOLLOWER_PLATFORM": "instagram"}):
            self.assertEqual(parse_args([]).platform, "instagram")
            self.assertEqual(parse_args(["--platform", "linkedin"]).platform, "linkedin")

    def test_instagram_profile_urls(self):
        self.assertEqual(INSTAGRAM.profile_url("http://instagram.com/Alice?igsh=123"), INSTAGRAM_ALICE)
        for url in (
            "https://www.instagram.com/", "https://www.instagram.com/accounts/login/",
            "https://www.instagram.com/explore/", "https://www.instagram.com/p/PostId/",
            "https://www.instagram.com/reel/ReelId/", "https://www.instagram.com/stories/alice/",
            "https://www.instagram.com/alice/followers/", "https://instagram.com/alice%2Fbob/",
            "https://instagram.com.fake.test/alice/", "https://fake.test/instagram.com/alice/",
        ):
            self.assertIsNone(INSTAGRAM.profile_url(url))
        self.assertIsNone(INSTAGRAM.profile_url(ALICE))

    def test_platform_state_isolated_and_legacy_cache_not_resurrected(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "urlcache.json").write_text(json.dumps({ALICE: "Alice"}), encoding="utf-8")
            (root / "suceedlist.csv").write_text("Alice\n", encoding="utf-8")
            linkedin = RunState(root, LINKEDIN)
            instagram = RunState(root, INSTAGRAM)
            linkedin.load()
            instagram.load()
            self.assertEqual(linkedin.completed, {ALICE})
            self.assertEqual(linkedin.profile_dir, root / "chrome_profile")
            self.assertEqual(instagram.profile_dir, root / "instagram" / "chrome_profile")
            self.assertEqual(instagram.completed, set())
            self.assertEqual(instagram.cache, {})
            instagram.remember(INSTAGRAM_ALICE, "Alice", "Data Ops")
            instagram.mark_completed(INSTAGRAM_ALICE, "Alice")
            linkedin.forget(ALICE)
            linkedin.load()
            instagram.load()
            self.assertEqual(linkedin.cache, {})
            self.assertEqual(instagram.completed, {INSTAGRAM_ALICE})

    def test_search_uses_requested_backends(self):
        search = SearchScraper(["brave", "duckduckgo"])
        search.engine = Mock()
        search.engine.text.side_effect = [[{"href": "https://unrelated.test/"}], [{"href": ALICE}]]
        search._wait = Mock(return_value=False)
        self.assertEqual(search.search_profile("alice"), [{"href": ALICE}])
        self.assertEqual([call.kwargs["backend"] for call in search.engine.text.call_args_list],
                         ["brave", "duckduckgo"])

    def test_completion_isolated_by_profile_path_even_with_same_basename(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            first = RunState(root, INSTAGRAM, profile_dir=root / "first" / "chrome")
            second = RunState(root, INSTAGRAM, profile_dir=root / "second" / "chrome")
            default = RunState(root, INSTAGRAM)
            first.remember(INSTAGRAM_ALICE, "Alice", "Data Ops")
            first.mark_completed(INSTAGRAM_ALICE, "Alice")
            (default.directory / "succeedlist.csv").write_text(f"Alice,{INSTAGRAM_ALICE}\n", encoding="utf-8")
            first.load()
            second.load()
            default.load()
            self.assertEqual(first.completed, {INSTAGRAM_ALICE})
            self.assertEqual(second.completed, set())
            self.assertEqual(second.lookup("Alice", "Data Ops"), INSTAGRAM_ALICE)
            self.assertEqual(default.completed, {INSTAGRAM_ALICE})
            self.assertNotEqual(first.csv_path, second.csv_path)


class TestCLI(TestCase):
    def test_exit_distinguishes_platform_stop_from_finished_spreadsheet(self):
        for result, expected in (
            (RunResult((ALICE,)), 0),
            (RunResult((ALICE,), "platform_block"), 3),
            (RunResult((ALICE,), "cancelled"), 130),
        ):
            with self.subTest(result=result), patch.dict(os.environ, {"HATZ_API_KEY": "test"}), patch(
                "linkedin_follower.hatz.HatzAdapter", return_value=Mock(aclose=AsyncMock())
            ), patch.object(Enrichinator, "run_parallel", return_value=result):
                self.assertEqual(main(["--platform", "linkedin"]), expected)


class TestWorkflow(IsolatedAsyncioTestCase):
    def runner(self, directory, process, people=None):
        @asynccontextmanager
        async def browser_session():
            try:
                yield Mock(process=process)
            finally:
                self.closed = True

        state = RunState(Path(directory))
        state.remember(ALICE, "Alice", "Data Ops")
        runner = Enrichinator(
            Mock(), Mock(), Mock(session=browser_session), state
        )
        runner.import_data = Mock(return_value=people or [Person("Alice", "Data Ops")])
        self.closed = False
        return runner

    async def test_process_and_resume_by_profile_url(self):
        with TemporaryDirectory() as directory:
            process = AsyncMock(return_value="sent_request")
            runner = self.runner(directory, process)
            statuses = []
            self.assertEqual(await runner.run_parallel(on_status=statuses.append), RunResult((ALICE,)))
            self.assertEqual([status.status for status in statuses],
                             ["searching", "queued", "processing", "sent_request"])
            self.assertTrue(self.closed)
            self.assertEqual(await runner.run_parallel(on_status=statuses.append), RunResult())
            process.assert_awaited_once_with(ALICE)
            self.assertEqual(statuses[-1].status, "already_completed")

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
            runner = self.runner(directory, process, [Person("Alice", "Data Ops"), Person("Sam", "Sales")])
            runner.engine.search_profile.side_effect = search
            task = asyncio.create_task(runner.run_parallel(stop_event=stop))
            await asyncio.wait_for(searching.wait(), timeout=2)
            await asyncio.wait_for(processed.wait(), timeout=2)
            stop.set()
            self.assertEqual(await asyncio.wait_for(task, timeout=2), RunResult((ALICE,), "cancelled"))
            self.assertTrue(self.closed)

    async def test_platform_block_returns_partial_completions(self):
        with TemporaryDirectory() as directory:
            process = AsyncMock(side_effect=["sent_request", "blocked"])
            runner = self.runner(directory, process, [Person("Alice", "Data Ops"), Person("Sam", "Sales")])
            runner.state.remember(SAM, "Sam", "Sales")
            self.assertEqual(await runner.run_parallel(), RunResult((ALICE,), "platform_block"))
            self.assertTrue(self.closed)
            runner.state.load()
            self.assertEqual(runner.state.completed, {ALICE})

    async def test_sign_in_requirement_reports_platform_stop(self):
        @asynccontextmanager
        async def signed_out():
            raise LoginRequiredError("LinkedIn login is required.")
            yield

        with TemporaryDirectory() as directory:
            process = AsyncMock()
            runner = self.runner(directory, process)
            runner.browser.session = signed_out
            self.assertEqual(await runner.run_parallel(), RunResult(stop_reason="platform_block"))
            process.assert_not_awaited()

    async def test_login_checks_feed_not_presence_of_profile_dir(self):
        page = AsyncMock()
        context = AsyncMock()
        page.url.return_value = "https://www.linkedin.com/login"
        with self.assertRaisesRegex(RuntimeError, "login is required"):
            await ensure_login(page, context)
        page.url.return_value = FEED_URL
        await ensure_login(page, context)
        page.goto.assert_awaited_with(FEED_URL, wait_until="domcontentloaded")

    async def test_already_pending_does_not_click(self):
        page = AsyncMock()
        page.url.return_value = ALICE
        stagehand = AsyncMock()
        stagehand.extract.return_value = Mock(data=ConnectionStatus(is_connected_or_pending=True, hit_limit=False))
        with patch("linkedin_follower.browser_driver.asyncio.sleep", new_callable=AsyncMock):
            self.assertEqual(await BrowserSession(stagehand, page).process(ALICE), "already_connected_or_pending")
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

    async def test_instagram_follow_outcomes(self):
        cases = [
            (["not_following", "following"], "followed", 1),
            (["not_following", "requested"], "requested", 1),
            (["following"], "already_following", 0),
            (["requested"], "requested", 0),
            (["blocked"], "blocked", 0),
            (["not_following", "blocked"], "blocked", 1),
            (["unknown"], "failed", 0),
            (["not_following", "not_following"], "failed", 1),
        ]
        for states, expected, actions in cases:
            with self.subTest(states=states):
                page, stagehand = AsyncMock(), AsyncMock()
                page.url.return_value = INSTAGRAM_ALICE
                stagehand.extract.side_effect = [Mock(data=FollowStatus(state=state)) for state in states]
                with patch("linkedin_follower.browser_driver.asyncio.sleep", new_callable=AsyncMock):
                    self.assertEqual(await BrowserSession(stagehand, page, INSTAGRAM).process(INSTAGRAM_ALICE),
                                     expected)
                self.assertEqual(stagehand.act.await_count, actions)
                if actions:
                    stagehand.act.assert_awaited_once_with(INSTAGRAM.action_instruction, page=page)

    async def test_instagram_follows_back(self):
        page, stagehand = AsyncMock(), AsyncMock()
        page.url.return_value = INSTAGRAM_ALICE
        label = "Follow Back"

        async def extract(instruction, schema, *, page):
            description = schema.model_fields["state"].description
            state = "following" if label == "Following" else (
                "not_following" if '"Follow Back"' in description else "unknown"
            )
            return Mock(data=schema(state=state))

        async def act(instruction, *, page):
            nonlocal label
            self.assertIn('"Follow Back"', instruction)
            label = "Following"

        stagehand.extract.side_effect = extract
        stagehand.act.side_effect = act
        with patch("linkedin_follower.browser_driver.asyncio.sleep", new_callable=AsyncMock):
            self.assertEqual(await BrowserSession(stagehand, page, INSTAGRAM).process(INSTAGRAM_ALICE), "followed")
        stagehand.act.assert_awaited_once()

    async def test_instagram_workflow_uses_platform_search_and_persists_success(self):
        with TemporaryDirectory() as directory:
            state = RunState(Path(directory), INSTAGRAM)
            scraper = SearchScraper(["brave"])
            scraper.engine = Mock()
            scraper.engine.text.return_value = [{"href": ALICE}, {"href": INSTAGRAM_ALICE}]
            scraper._wait = Mock(return_value=False)
            hatz = Mock()
            hatz.chud_ai.return_value = "https://instagram.com/Alice"
            process = AsyncMock(return_value="requested")

            @asynccontextmanager
            async def session():
                yield Mock(process=process)

            runner = Enrichinator(hatz, scraper, Mock(session=session), state)
            runner.import_data = Mock(return_value=[Person("Alice", "Data Ops")])
            self.assertEqual(await runner.run_parallel(), RunResult((INSTAGRAM_ALICE,)))
            scraper.engine.text.assert_called_once_with("site:instagram.com Alice Data Ops", max_results=5,
                                                         backend="brave")
            hatz.chud_ai.assert_called_once_with([{"href": INSTAGRAM_ALICE}], "Alice", "Data Ops",
                                                 platform=INSTAGRAM)
            state.load()
            self.assertEqual(state.completed, {INSTAGRAM_ALICE})

    async def test_redirect_to_different_profile_clears_cache_and_continues(self):
        page = AsyncMock()
        page.url.side_effect = [SAM, SAM]
        stagehand = AsyncMock()
        stagehand.extract.return_value = Mock(data=ConnectionStatus(is_connected_or_pending=True, hit_limit=False))
        browser = BrowserSession(stagehand, page)
        with TemporaryDirectory() as directory:
            runner = self.runner(directory, browser.process, [Person("Alice", "Data Ops"), Person("Sam", "Sales")])
            runner.state.remember(SAM, "Sam", "Sales")
            statuses = []
            with patch("linkedin_follower.browser_driver.asyncio.sleep", new_callable=AsyncMock):
                self.assertEqual(await runner.run_parallel(on_status=statuses.append), RunResult((SAM,)))
            runner.state.load()
            self.assertIsNone(runner.state.lookup("Alice", "Data Ops"))
            self.assertEqual(runner.state.lookup("Sam", "Sales"), SAM)
            self.assertEqual([(status.url, status.status) for status in statuses if status.status in
                              {"failed", "already_connected_or_pending"}],
                             [(ALICE, "failed"), (SAM, "already_connected_or_pending")])
            stagehand.act.assert_not_awaited()

    async def test_redirect_to_login_remains_blocked(self):
        page = AsyncMock()
        page.url.return_value = "https://www.linkedin.com/login"
        stagehand = AsyncMock()
        with patch("linkedin_follower.browser_driver.asyncio.sleep", new_callable=AsyncMock):
            self.assertEqual(await BrowserSession(stagehand, page).process(ALICE), "blocked")
        stagehand.act.assert_not_awaited()
