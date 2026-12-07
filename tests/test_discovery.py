import io
import os
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

from requests import HTTPError

from linkedin_follower.cli import main, parse_args
from linkedin_follower.discovery import CompanySearch, DiscoveredProfile, discover_profiles
from linkedin_follower.hatz import HatzAdapter
from linkedin_follower.platforms import LINKEDIN
from linkedin_follower.search_scraper import SearchScraper

TODD = "https://www.linkedin.com/in/todd/"
AMBER = "https://www.linkedin.com/in/amber/"


class TestDiscovery(TestCase):
    def test_search_continues_after_an_engine_returns_only_unverified_profiles(self):
        search = SearchScraper(["brave", "duckduckgo", "google"])
        search._wait = Mock(return_value=False)
        search.engine = Mock()
        search.engine.text.side_effect = [[{"href": TODD}], [{"href": AMBER}]]
        hatz = Mock()
        hatz.verify_company_profile.side_effect = [None, ("Amber", "Recruiter")]
        options = CompanySearch("Acme", ("recruiter",), limit=1)

        self.assertEqual(discover_profiles(search, hatz, options), [
            DiscoveredProfile("Amber", "Acme", "Recruiter", AMBER),
        ])
        self.assertEqual([call.kwargs["backend"] for call in search.engine.text.call_args_list],
                         ["brave", "duckduckgo"])
        search.engine.text.reset_mock(side_effect=True)
        search.engine.text.side_effect = [[{"href": TODD}]]
        self.assertEqual(search.search_profile("todd"), [{"href": TODD}])
        search.engine.text.assert_called_once()

    def test_empty_backend_skips_backoff_but_transient_failure_still_backs_off(self):
        search = SearchScraper(["brave", "duckduckgo", "google"])
        search._wait = Mock(return_value=False)
        empty = Mock(provider="empty")
        empty.search.return_value = []
        timeout = Mock(provider="timeout")
        timeout.search.side_effect = TimeoutError("timed out")
        hatz = Mock()
        options = CompanySearch("Acme", ("recruiter",))

        with patch.object(search.engine, "_get_engines", side_effect=[[empty], [timeout], [empty]]) as engines:
            self.assertEqual(discover_profiles(search, hatz, options), [])
        self.assertEqual([call.args[1] for call in engines.call_args_list], ["brave", "duckduckgo", "google"])
        self.assertEqual([call.args[0] for call in search._wait.call_args_list[1:]], [20])
        hatz.verify_company_profile.assert_not_called()

    def test_verifier_rejects_missing_or_malformed_evidence(self):
        hatz = HatzAdapter.__new__(HatzAdapter)
        hatz._profile_match = Mock(side_effect=['null', '{"name":"Todd"}', '{"name":"Amber","role":"Recruiter"}'])
        candidate = {"href": AMBER, "body": "Current recruiter at Acme in Toronto"}
        self.assertIsNone(hatz.verify_company_profile(candidate, "Acme", "recruiter", "Toronto"))
        self.assertIsNone(hatz.verify_company_profile(candidate, "Acme", "recruiter", "Toronto"))
        self.assertEqual(hatz.verify_company_profile(candidate, "Acme", "recruiter", "Toronto"), ("Amber", "Recruiter"))
        self.assertIn("currently holds", hatz._profile_match.call_args.args[0])

    def test_verifies_deduplicates_and_caps_matches(self):
        search = Mock()
        search.iter_profile_batches.return_value = [[
            {"href": "https://example.com/"},
            {"href": TODD},
            {"href": TODD + "?trk=duplicate"},
            {"href": "https://linkedin.com/in/todd-namesake/"},
            {"href": AMBER},
        ]]
        hatz = Mock()
        hatz.verify_company_profile.side_effect = [("Todd", "Recruiter"), None, ("Amber", "Talent Partner")]
        options = CompanySearch("Acme", ("recruiter", "talent partner"), "Toronto", 2)
        self.assertEqual(discover_profiles(search, hatz, options), [
            DiscoveredProfile("Todd", "Acme", "Recruiter", TODD),
            DiscoveredProfile("Amber", "Acme", "Talent Partner", AMBER),
        ])
        search.iter_profile_batches.assert_called_once()
        self.assertEqual(search.iter_profile_batches.call_args.args[0], 'site:linkedin.com/in "Acme" "recruiter" "Toronto"')
        self.assertIs(search.iter_profile_batches.call_args.kwargs["platform"], LINKEDIN)
        self.assertEqual(hatz.verify_company_profile.call_count, 3)

    def test_dry_run_exports_without_constructing_browser(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"HATZ_API_KEY": "test"}), patch(
            "linkedin_follower.hatz.HatzAdapter", return_value=Mock(aclose=AsyncMock())
        ), patch("linkedin_follower.cli.discover_profiles", return_value=[
            DiscoveredProfile("Amber", "Acme", "Recruiter", AMBER)
        ]), patch("linkedin_follower.browser_driver.BrowserDriver") as browser, redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main([
                "--platform", "linkedin", "--company", "Acme", "--role", "recruiter",
                "--state-dir", directory, "--dry-run",
            ]), 0)
            browser.assert_not_called()
            self.assertIn("Amber", output.getvalue())
            self.assertIn(f"Amber,Acme,Recruiter,{AMBER}", (Path(directory) / "company-search.csv").read_text())

    def test_dry_run_does_not_replace_csv_when_hatz_request_fails(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"HATZ_API_KEY": "test"}), patch.object(
            SearchScraper, "iter_profile_batches", return_value=[[{"href": AMBER}]]
        ), patch("linkedin_follower.hatz.rq.post") as post, patch(
            "linkedin_follower.browser_driver.BrowserDriver"
        ) as browser, redirect_stdout(io.StringIO()):
            post.return_value.raise_for_status.side_effect = HTTPError("401 Unauthorized")
            path = Path(directory) / "company-search.csv"
            path.write_text("previous results\n", encoding="utf-8")

            code = main([
                "--company", "Acme", "--role", "recruiter", "--state-dir", directory, "--dry-run",
            ])
            self.assertEqual((code, path.read_text(encoding="utf-8")), (1, "previous results\n"))
            browser.assert_not_called()

    def test_rejects_workbook_input_and_instagram(self):
        for extra in (["--input", "data.xlsx"], ["--platform", "instagram"]):
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                parse_args(["--company", "Acme", "--role", "recruiter", *extra])
