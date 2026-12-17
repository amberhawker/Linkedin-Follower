import asyncio
import io
import os
import signal
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import AsyncMock, Mock, patch

from requests import ConnectionError, HTTPError, ReadTimeout, Response

from linkedin_follower.cli import main, parse_args
from linkedin_follower.discovery import (
    CompanySearch, DiscoveredProfile, discover_profiles, find_person_profile, iter_person_profile_batches,
)
from linkedin_follower.hatz import HatzAdapter, HatzProfileMatchError, HatzTransientProfileMatchError
from linkedin_follower.platforms import FACEBOOK, INSTAGRAM, LINKEDIN, PLATFORMS, TWITTER
from linkedin_follower.run_debug import progress_sink, sink
from linkedin_follower.search_scraper import SearchScraper

TODD = "https://www.linkedin.com/in/todd/"
AMBER = "https://www.linkedin.com/in/amber/"


class TestDiscovery(TestCase):
    def test_find_all_searches_beyond_fifty_people_and_exhausts_every_role(self):
        search = SearchScraper(["yahoo"])
        search._wait = Mock(return_value=False)
        first_page = [{"href": f"https://www.linkedin.com/in/person-{index}/"} for index in range(50)]
        second_page = [{"href": TODD}]
        search.engine.text = Mock(side_effect=[first_page, second_page, second_page, [{"href": AMBER}], []])
        hatz = Mock()
        hatz.verify_company_profile.return_value = ("Match", "Recruiter")
        options = parse_args(["--company", "Acme", "--role", "Recruiter", "--role", "Sourcer", "--find-all"])

        self.assertIsNone(options.company_search.limit)
        matches = discover_profiles(search, hatz, options.company_search)
        self.assertEqual(len(matches), 52)
        self.assertEqual([match.url for match in matches[-2:]], [TODD, AMBER])
        self.assertEqual([call.kwargs["page"] for call in search.engine.text.call_args_list], [1, 2, 3, 1, 2])
        self.assertIn('"Sourcer"', search.engine.text.call_args.args[0])

    def test_find_all_brave_pages_once_per_query_and_stops_after_success(self):
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "test-token"}):
            search = SearchScraper(["yahoo", "brave", "duckduckgo", "brave"])
        search._wait = Mock(return_value=False)
        search.engine.text = Mock(return_value=[])
        for page_count in (2, 10):
            with self.subTest(page_count=page_count):
                search.engine.text.reset_mock()
                urls = [[f"https://www.linkedin.com/in/person-{page * 20 + index}/" for index in range(20)]
                        for page in range(page_count)]
                responses = [Mock(status_code=200, json=Mock(return_value={
                    "query": {"more_results_available": page_count == 10 or page < page_count - 1},
                    "web": {"results": [{"url": url} for url in page_urls]},
                })) for page, page_urls in enumerate(urls)]
                cache = {}
                with patch("linkedin_follower.search_scraper.requests.get", side_effect=responses) as request:
                    for _ in range(2):
                        batch, = search.iter_profile_batches("Acme", max_results=None, brave_pages=cache)
                        self.assertEqual([row["href"] for row in batch], [url for page_urls in urls for url in page_urls])
                self.assertEqual([(call.kwargs["params"]["count"], call.kwargs["params"]["offset"])
                                  for call in request.call_args_list], [(20, offset) for offset in range(page_count)])
                self.assertEqual([call.kwargs["backend"] for call in search.engine.text.call_args_list],
                                 ["yahoo", "yahoo"])

    def test_find_all_cancels_before_fetching_another_page(self):
        search = SearchScraper(["yahoo"])
        search._wait = Mock(return_value=False)
        search.engine.text = Mock(return_value=[{"href": TODD}])
        hatz = Mock()
        hatz.verify_company_profile.return_value = ("Todd", "Recruiter")
        checked = []
        discover_profiles(search, hatz, CompanySearch("Acme", ("Recruiter",), limit=None),
                          stop_check=lambda: bool(checked), progress=lambda searched, *_: checked.append(searched))
        self.assertEqual(checked, [1])
        search.engine.text.assert_called_once()

    def test_find_all_cross_platform_lookup_keeps_normal_brave_limit(self):
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "test-token"}):
            search = SearchScraper(["brave"])
        search._wait = Mock(return_value=False)
        related = "https://www.instagram.com/todd/"
        related_query = INSTAGRAM.search_query("Todd", "Acme")
        queries = {
            'site:linkedin.com/in "Acme" "Recruiter"': [TODD],
            related_query: [related] + [f"https://www.instagram.com/other{index}/" for index in range(4)],
        }

        def page(query, count, offset):
            return [{"url": url} for url in queries.get(query, ())], query == related_query

        search._brave_api_page = Mock(side_effect=page)
        hatz = Mock()
        hatz.verify_company_profile.return_value = ("Todd", "Recruiter")
        hatz.chud_ai.return_value = related
        with patch.dict(PLATFORMS, {"linkedin": LINKEDIN, "instagram": INSTAGRAM}, clear=True):
            matches = discover_profiles(search, hatz, CompanySearch("Acme", ("Recruiter",), limit=None, platform="all"))

        self.assertEqual([match.url for match in matches], [TODD, related])
        self.assertEqual([call.args for call in search._brave_api_page.call_args_list], [
            ('site:linkedin.com/in "Acme" "Recruiter"', 20, 0),
            (related_query, 5, 0),
            ('site:instagram.com "Acme" "Recruiter"', 20, 0),
        ])

    def test_find_all_falls_through_when_brave_is_rate_limited(self):
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "test-token"}):
            search = SearchScraper(["brave", "duckduckgo", "brave"])
        search._wait = Mock(return_value=False)
        search.engine.text = Mock(side_effect=[[{"href": TODD}], []])
        with patch("linkedin_follower.search_scraper.requests.get", return_value=Mock(status_code=429)) as request, \
             self.assertLogs("linkedin_follower.search_scraper", "WARNING"):
            self.assertEqual(list(search.iter_profile_batches("Acme", max_results=None)), [[{"href": TODD}]])
        request.assert_called_once()
        self.assertEqual([call.kwargs["backend"] for call in search.engine.text.call_args_list],
                         ["duckduckgo", "duckduckgo"])

    def test_brave_api_runs_after_yahoo_when_yahoo_has_no_profiles(self):
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "test-token"}):
            search = SearchScraper()
        search._wait = Mock(return_value=False)
        search.engine.text = Mock(return_value=[{"href": "https://example.test/"}])
        payload = {"web": {"results": [
            {"url": TODD, "title": "Todd", "description": "Todd at Acme"},
            {"url": "https://example.test/"},
        ]}}
        with patch("linkedin_follower.search_scraper.requests.get",
                   return_value=Mock(status_code=200, json=Mock(return_value=payload))) as request:
            self.assertEqual(search.search_profile("linkedin Todd Acme"),
                             [{"href": TODD, "title": "Todd", "body": "Todd at Acme"}])
        search.engine.text.assert_called_once_with("linkedin Todd Acme", max_results=5, backend="yahoo")
        request.assert_called_once_with(
            "https://api.search.brave.com/res/v1/web/search",
            params={"q": "linkedin Todd Acme", "count": 5, "offset": 0, "result_filter": "web"},
            headers={"X-Subscription-Token": "test-token"}, timeout=10, allow_redirects=False,
        )

    def test_yahoo_profile_does_not_use_brave_api_quota(self):
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "test-token"}):
            search = SearchScraper()
        search._wait = Mock(return_value=False)
        search.engine.text = Mock(return_value=[{"href": TODD}])
        with patch("linkedin_follower.search_scraper.requests.get") as request:
            self.assertEqual(search.search_profile("linkedin Todd Acme"), [{"href": TODD}])
        request.assert_not_called()
        self.assertEqual(search.last_provider, "yahoo")

    def test_brave_api_error_falls_through_and_no_key_keeps_public_brave(self):
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "test-token"}):
            search = SearchScraper(["brave", "duckduckgo"])
        search._wait = Mock(return_value=False)
        search.engine.text = Mock(return_value=[{"href": AMBER}])
        with patch("linkedin_follower.search_scraper.requests.get", return_value=Mock(status_code=429)), \
             self.assertLogs("linkedin_follower.search_scraper", "WARNING") as logs:
            self.assertEqual(search.search_profile("linkedin Amber"), [{"href": AMBER}])
        self.assertEqual(logs.output, ["WARNING:linkedin_follower.search_scraper:Brave Search API returned HTTP 429."])
        search.engine.text.assert_called_once_with("linkedin Amber", max_results=5, backend="duckduckgo")
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": ""}):
            public = SearchScraper(["brave"])
        public._wait = Mock(return_value=False)
        public.engine.text = Mock(return_value=[{"href": AMBER}])
        self.assertEqual(public.search_profile("linkedin Amber"), [{"href": AMBER}])
        public.engine.text.assert_called_once_with("linkedin Amber", max_results=5, backend="brave")

    def test_brave_api_paginates_for_company_discovery_and_honors_limit(self):
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "test-token"}):
            search = SearchScraper(["brave"])
        search._wait = Mock(return_value=False)
        pages = [Mock(status_code=200, json=Mock(return_value={"web": {"results": [
            {"url": f"https://linkedin.com/in/profile-{offset + index}/"} for index in range(20)
        ]}})) for offset in (0, 20)]
        with patch("linkedin_follower.search_scraper.requests.get", side_effect=pages) as request:
            batch, = search.iter_profile_batches("site:linkedin.com/in Acme", max_results=21)
        self.assertEqual(len(batch), 21)
        self.assertEqual(batch[-1]["href"], "https://linkedin.com/in/profile-20/")
        self.assertEqual([(call.kwargs["params"]["count"], call.kwargs["params"]["offset"])
                          for call in request.call_args_list], [(20, 0), (20, 1)])

    def test_default_backend_order_with_and_without_brave_api_key(self):
        for key, expected in (
            ("test-token", ["yahoo", "Brave API", "duckduckgo"]),
            ("", ["yahoo", "brave", "duckduckgo"]),
        ):
            with self.subTest(api=bool(key)), patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": key}):
                search = SearchScraper()
                search._wait = Mock(return_value=False)
                attempts = []

                def scraped(*args, backend, **kwargs):
                    attempts.append(backend)
                    return []

                def api(*args):
                    attempts.append("Brave API")
                    return []

                search.engine.text = Mock(side_effect=scraped)
                search._brave_api_results = Mock(side_effect=api)
                self.assertEqual(list(search.iter_profile_batches("Acme")), [])
                self.assertEqual(attempts, expected)

    def test_brave_api_routes_explicit_brave_out_of_a_ddgs_group(self):
        args = parse_args(["--engines", "yahoo,brave,duckduckgo"])
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "test-token"}):
            search = SearchScraper(args.engines)
        search._wait = Mock(return_value=False)
        search.engine.text = Mock(side_effect=[[], [{"href": AMBER}]])
        payload = {"web": {"results": [{"url": TODD}]}}
        with patch("linkedin_follower.search_scraper.requests.get",
                   return_value=Mock(status_code=200, json=Mock(return_value=payload))) as request:
            batches = list(search.iter_profile_batches("Acme"))
        self.assertEqual([[row["href"] for row in batch] for batch in batches], [[TODD], [AMBER]])
        request.assert_called_once()
        self.assertEqual([call.kwargs["backend"] for call in search.engine.text.call_args_list],
                         ["yahoo", "duckduckgo"])

    def test_brave_api_does_not_send_empty_group_entries_to_ddgs(self):
        args = parse_args(["--engines", "brave,"])
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "test-token"}):
            search = SearchScraper(args.engines)
        search._wait = Mock(return_value=False)
        search.engine.text = Mock(return_value=[{"href": AMBER}])
        with patch("linkedin_follower.search_scraper.requests.get",
                   return_value=Mock(status_code=200, json=Mock(return_value={"web": {"results": []}}))):
            self.assertEqual(search.search_profile("Acme"), [])
        search.engine.text.assert_not_called()

    def test_brave_api_follows_more_results_flag_on_short_pages(self):
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "test-token"}):
            search = SearchScraper(["brave"])
        search._wait = Mock(return_value=False)
        pages = [Mock(status_code=200, json=Mock(return_value={
            "query": {"more_results_available": more}, "web": {"results": [{"url": url}]},
        })) for url, more in [(TODD, True), (AMBER, False)]]
        with patch("linkedin_follower.search_scraper.requests.get", side_effect=pages) as request:
            self.assertEqual([row["href"] for row in search.search_profile("Acme")], [TODD, AMBER])
        self.assertEqual([call.kwargs["params"]["offset"] for call in request.call_args_list], [0, 1])

    def test_brave_api_counts_unique_urls_across_overlapping_pages(self):
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "test-token"}):
            search = SearchScraper(["brave"])
        search._wait = Mock(return_value=False)
        pages = [Mock(status_code=200, json=Mock(return_value={
            "query": {"more_results_available": True},
            "web": {"results": [{"url": f"https://linkedin.com/in/profile-{index}/"} for index in indexes]},
        })) for indexes in (range(20), range(20), range(20, 40), range(40, 60))]
        with patch("linkedin_follower.search_scraper.requests.get", side_effect=pages) as request:
            batch = search.search_profile("Acme", max_results=50)
        self.assertEqual([row["href"] for row in batch],
                         [f"https://linkedin.com/in/profile-{index}/" for index in range(50)])
        self.assertEqual([call.kwargs["params"]["offset"] for call in request.call_args_list], [0, 1, 2, 3])

    def test_brave_api_keeps_earlier_results_when_a_later_page_fails(self):
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "test-token"}):
            search = SearchScraper(["brave", "duckduckgo"])
        search._wait = Mock(return_value=False)
        search.engine.text = Mock(return_value=[{"href": AMBER}])
        payload = {"query": {"more_results_available": True}, "web": {"results": [{"url": TODD}]}}
        pages = [Mock(status_code=200, json=Mock(return_value=payload)), Mock(status_code=429)]
        messages, progress = [], []
        verbose_token = sink.set(messages.append)
        progress_token = progress_sink.set(progress.append)
        try:
            with patch("linkedin_follower.search_scraper.requests.get", side_effect=pages), \
                 self.assertLogs("linkedin_follower.search_scraper", "WARNING") as logs:
                self.assertEqual([row["href"] for row in search.search_profile("Acme")], [TODD])
        finally:
            progress_sink.reset(progress_token)
            sink.reset(verbose_token)
        self.assertIn("HTTP 429", logs.output[0])
        self.assertEqual(progress, ["Searching Brave API…"])
        self.assertRegex(messages[0], r"Brave API · query 'Acme' · offset 0 · 1 results · HTTP 200 · [\d.]+s")
        self.assertRegex(messages[1], r"Brave API · query 'Acme' · offset 1 · 0 results · HTTP 429 · [\d.]+s")
        search.engine.text.assert_not_called()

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

    def test_people_search_uses_fallback_after_later_brave_page_hits_limit(self):
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": "test-token"}):
            search = SearchScraper()
        search._wait = Mock(return_value=False)
        search.engine.text = Mock(side_effect=[[], [{"href": AMBER}]])
        payload = {"query": {"more_results_available": True}, "web": {"results": [{"url": TODD}]}}
        pages = [Mock(status_code=200, json=Mock(return_value=payload)), Mock(status_code=429)]
        hatz = HatzAdapter.__new__(HatzAdapter)
        hatz._profile_match = Mock(side_effect=[
            'The company is not clear. {"reason":"company"}',
            'Verified current role. {"name":"Amber","role":"Recruiter"}',
        ])
        with patch("linkedin_follower.search_scraper.requests.get", side_effect=pages), \
             self.assertLogs("linkedin_follower.search_scraper", "WARNING"):
            self.assertEqual(discover_profiles(search, hatz, CompanySearch("Acme", ("recruiter",), limit=1)),
                             [DiscoveredProfile("Amber", "Acme", "Recruiter", AMBER)])
        self.assertEqual(hatz._profile_match.call_count, 2)
        self.assertEqual(search.last_provider, "duckduckgo")
        self.assertEqual([call.kwargs["backend"] for call in search.engine.text.call_args_list],
                         ["yahoo", "duckduckgo"])

    def test_workbook_match_tries_later_providers_after_hatz_rejects_first_batch(self):
        search = SearchScraper(("yahoo", "brave", "duckduckgo"))
        search.brave_api_key = ""
        search._wait = Mock(return_value=False)
        search.engine = Mock()
        search.engine.text.side_effect = [[{"href": TODD}], [{"href": AMBER}]]
        hatz = Mock()
        hatz.chud_ai.side_effect = [None, AMBER]

        self.assertEqual(find_person_profile(search, hatz, LINKEDIN, "Amber", "Acme", lambda: False), AMBER)
        self.assertEqual([call.kwargs["backend"] for call in search.engine.text.call_args_list], ["yahoo", "brave"])
        self.assertEqual(search.last_provider, "brave")

    def test_workbook_match_falls_back_to_a_name_only_query(self):
        contextual = LINKEDIN.search_query("Amber Hawker", "Acme")
        bare = LINKEDIN.search_query("Amber Hawker", "").strip()
        search = Mock()

        def batches(query, stop_check=None, *, platform, **kwargs):
            return [[{"href": AMBER}]] if query == bare else []

        search.iter_profile_batches.side_effect = batches
        hatz = Mock()
        hatz.chud_ai.return_value = AMBER

        self.assertEqual(find_person_profile(search, hatz, LINKEDIN, "Amber Hawker", "Acme", lambda: False), AMBER)
        self.assertEqual(
            [call.args[0] for call in search.iter_profile_batches.call_args_list],
            [contextual, bare],
        )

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

    def test_company_discovery_skips_yahoo_title_with_multiple_profile_results(self):
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": ""}):
            search = SearchScraper(["yahoo", "duckduckgo"])
        search._wait = Mock(return_value=False)
        glued = {
            "href": "https://www.linkedin.com/in/apenwarr/",
            "title": "Avery Pennarun - Tailscale | LinkedIn"
                     "Roberto Caputo - Software Engineer at Tailscale | LinkedIn"
                     "Alex Grekaner – Senior Software Engineer at Tailscale | LinkedIn",
        }
        emoji_glued = {
            "href": "https://www.linkedin.com/in/engineer/",
            "title": "Avery Pennarun - Tailscale | LinkedIn🚀 Roberto Caputo - Software Engineer | LinkedIn",
        }
        clean = {"href": "https://www.linkedin.com/in/robertocaputo/",
                 "title": "Roberto Caputo - Software Engineer at Tailscale | LinkedIn"}
        search.engine.text = Mock(side_effect=[[glued, emoji_glued], [clean]])
        hatz = Mock()
        hatz.verify_company_profile.return_value = ("Roberto Caputo", "Software Engineer")
        messages = []
        token = sink.set(messages.append)
        try:
            matches = discover_profiles(search, hatz, CompanySearch("Tailscale", ("Software",), limit=1))
        finally:
            sink.reset(token)

        self.assertEqual([match.url for match in matches], [clean["href"]])
        hatz.verify_company_profile.assert_called_once_with(
            clean, "Tailscale", "Software", "", platform=LINKEDIN)
        for result in (glued, emoji_glued):
            self.assertIn(f"Search · yahoo · dropped combined result title · {result['href']}", messages)

    def test_scraped_titles_can_mention_the_platform_before_the_final_suffix(self):
        with patch.dict(os.environ, {"BRAVE_SEARCH_API_KEY": ""}):
            search = SearchScraper(["yahoo"])
        search._wait = Mock(return_value=False)
        results = [
            {"href": TODD, "title": "Jane Doe - Recruiter | LinkedIn Talent Solutions | LinkedIn"},
            {"href": AMBER, "title": "Jane Doe | LinkedIn Ads Specialist | LinkedIn"},
            {"href": TODD, "title": "Jane Doe | LinkedIn…"},
            {"href": AMBER, "title": "Jane Doe | LinkedIn."},
            {"href": TODD, "title": "Jane Doe | LinkedIn\u00a0Ads Specialist"},
        ]
        search.engine.text = Mock(return_value=results)

        self.assertEqual(search.search_profile("Jane Doe"), results)

    def test_verifier_rejects_missing_or_malformed_evidence(self):
        hatz = HatzAdapter.__new__(HatzAdapter)
        hatz._profile_match = Mock(side_effect=['null', '{"name":"Todd"}', '{"name":"Amber","role":"Recruiter"}'])
        candidate = {"href": AMBER, "body": "Current recruiter at Acme in Toronto"}
        self.assertIsNone(hatz.verify_company_profile(candidate, "Acme", "recruiter", "Toronto"))
        self.assertIsNone(hatz.verify_company_profile(candidate, "Acme", "recruiter", "Toronto"))
        self.assertEqual(hatz.verify_company_profile(candidate, "Acme", "recruiter", "Toronto"), ("Amber", "Recruiter"))
        self.assertIn("currently holds", hatz._profile_match.call_args.args[0])

    def test_verifier_logs_rejected_candidate_and_reason(self):
        hatz = HatzAdapter.__new__(HatzAdapter)
        hatz._profile_match = Mock(return_value='{"reason":"role"}')
        messages = []
        token = sink.set(messages.append)
        try:
            candidate = {"title": "Amber at Acme", "href": AMBER}
            self.assertIsNone(hatz.verify_company_profile(candidate, "Acme", "recruiter", ""))
        finally:
            sink.reset(token)
        self.assertEqual(messages, [f"Hatz · rejected Amber at Acme · {AMBER} · role"])

    def test_verifier_extracts_the_last_decision_from_wrapped_replies(self):
        hatz = HatzAdapter.__new__(HatzAdapter)
        candidate = {"title": "Roberto Caputo - Software Engineer at Tailscale", "href": TODD}
        for answer, expected, reason in (
            ('**Analysis:** Company: Tailscale ✓; Role: Software Engineer ✓.\n'
             '{"name":"Roberto Caputo","role":"Software Engineer"}\n'
             'Evidence: {"company":"Tailscale"}', ("Roberto Caputo", "Software Engineer"), None),
            ('Verified result:\n```json\n{"name":"Roberto Caputo","role":"Software Engineer"}\n```',
             ("Roberto Caputo", "Software Engineer"), None),
            ('Initial guess: {"name":"Roberto Caputo","role":"Software Engineer"}. '
             'Updated assessment: the listing is for a past role. {"reason":"role"}', None, "role"),
            ('Initial guess: {"name":"Roberto Caputo","role":"Software Engineer"}.\n'
             'Uncertain after checking the listing:\n```json\nnull\n```', None, "no verified match"),
            ('Initial guess: {"name":"Roberto Caputo","role":"Software Engineer"}.\n'
             'Final decision: null', None, "no verified match"),
            ('Initial guess: {"name":"Roberto Caputo","role":"Software Engineer"}.\n'
             'Final decision: **null**. ', None, "no verified match"),
            ('{"name":"Roberto Caputo","role":"Software Engineer"}\nThis is not null because the role matches.',
             ("Roberto Caputo", "Software Engineer"), None),
            ('{"name":"Roberto Caputo","role":"Software Engineer"}\nEvidence: {"location":null}',
             ("Roberto Caputo", "Software Engineer"), None),
        ):
            with self.subTest(answer=answer):
                hatz._profile_match = Mock(return_value=answer)
                messages = []
                token = sink.set(messages.append)
                try:
                    self.assertEqual(hatz.verify_company_profile(candidate, "Tailscale", "Software", ""), expected)
                finally:
                    sink.reset(token)
                if reason:
                    self.assertEqual(messages, [f"Hatz · rejected {candidate['title']} · {TODD} · {reason}"])
                self.assertIn("Do not include analysis, Markdown", hatz._profile_match.call_args.args[0])


    def test_person_profile_batches_keep_prior_same_name_candidates(self):
        first_todd = {"href": TODD, "title": "Todd | LinkedIn", "body": "Todd is on LinkedIn"}
        other_todd = {
            "href": "https://www.linkedin.com/in/todd-two/",
            "title": "Todd | LinkedIn",
            "body": "Todd is on LinkedIn",
        }
        changed_other = dict(other_todd, body="Todd, recruiter at Acme")
        search = Mock()
        contextual = LINKEDIN.search_query("Todd", "Acme")

        def batches(query, stop_check=None, *, platform, **kwargs):
            return [[first_todd, other_todd]] if query == contextual else [[first_todd, changed_other]]

        search.iter_profile_batches.side_effect = batches

        batches_out = list(iter_person_profile_batches(search, LINKEDIN, "Todd", "Acme", lambda: False))

        self.assertEqual(len(batches_out), 2)
        self.assertEqual([candidate["href"] for candidate in batches_out[1][1]], [TODD, other_todd["href"]])
        self.assertIn("Todd is on LinkedIn\nTodd, recruiter at Acme", batches_out[1][1][1]["body"])

    def test_workbook_verifier_extracts_only_an_unambiguous_candidate_url(self):
        hatz = HatzAdapter.__new__(HatzAdapter)
        candidates = [
            {"href": TODD, "title": "Todd | LinkedIn", "body": "Todd works at Acme"},
            {"href": AMBER, "title": "Amber | LinkedIn", "body": "Amber is on LinkedIn"},
        ]
        for answer, expected in (
            (TODD, TODD),
            (TODD.replace("https://", "HTTPS://"), TODD),
            (f"**Analysis:** Todd works at Acme.\nBest match: [Todd]({TODD}).", TODD),
            ("Best match: https://linkedin.com/in/todd.", TODD),
            (f"Analysis: Todd works at Acme.\n```\n{TODD}\n```", TODD),
            ("The match is https://www.linkedin.com/in/someone-else/", None),
            (f"The two possible profiles are {TODD} and {AMBER}.", None),
            (f"Analysis: {TODD} looks promising.\nSelected URL: <URL>", None),
            (f"Analysis: compared {AMBER} to {TODD}.\nSelected URL: {TODD}", TODD),
            (f"I can't verify {TODD}.", None),
            (f"{TODD} does not match.\nnone", None),
            ("none", None),
        ):
            with self.subTest(answer=answer):
                hatz._profile_match = Mock(return_value=answer)
                self.assertEqual(hatz.chud_ai(candidates, "Todd", "Acme"), expected)
        prompt = hatz._profile_match.call_args.args[0]
        self.assertIn("supporting evidence, not required fields", prompt)
        self.assertIn("do not reject merely because one supplied detail is absent", prompt)
        self.assertIn("multiple plausible candidates", prompt)
        self.assertIn("independent corroborating detail", prompt)

    def test_profile_url_normalization_ignores_parenthesized_query_parameters(self):
        for platform, url in ((LINKEDIN, TODD), (INSTAGRAM, "https://www.instagram.com/todd/")):
            with self.subTest(platform=platform.key):
                self.assertEqual(platform.profile_url(f"{url}?trk=source(campaign)"), url)
                self.assertEqual(platform.profile_url(f"{url}?trk=source"), url)

    def test_company_search_skips_transient_hatz_errors_and_checks_the_next_candidate(self):
        unavailable = Response()
        unavailable.status_code = 503
        for error, reason in ((ReadTimeout(), "ReadTimeout"), (ConnectionError(), "ConnectionError"),
                              (HTTPError(response=unavailable), "HTTP 503")):
            with self.subTest(reason=reason):
                search = Mock()
                search.iter_profile_batches.return_value = [[{"href": TODD}], [{"href": AMBER}]]
                hatz = HatzAdapter.__new__(HatzAdapter)
                hatz.hatz_api_key = "test-token"
                hatz.hatz_url = "https://example.test"
                hatz.hatz_model = "test-model"
                success = Mock()
                success.json.return_value = {"choices": [{"message": {
                    "content": '{"name":"Amber","role":"Recruiter"}',
                }}]}
                diagnostics, activity = [], []
                progress = Mock()
                token = sink.set(diagnostics.append)
                progress_token = progress_sink.set(activity.append)
                try:
                    with patch("linkedin_follower.hatz.rq.post", side_effect=[error, success]):
                        matches = discover_profiles(search, hatz, CompanySearch("Acme", ("Recruiter",), limit=1),
                                                    progress=progress)
                finally:
                    progress_sink.reset(progress_token)
                    sink.reset(token)
                self.assertEqual(matches, [DiscoveredProfile("Amber", "Acme", "Recruiter", AMBER)])
                self.assertIn(f"Hatz · skipped {TODD} · {reason}", diagnostics)
                self.assertEqual([call.args[0] for call in progress.call_args_list], [1, 2])
                self.assertEqual([call.args[2] for call in progress.call_args_list], [0, 0])
                skip_reason = "timed out" if reason == "ReadTimeout" else "temporarily unavailable"
                self.assertEqual(activity, ["Hatz · checking up to 1 candidate",
                                            f"Hatz {skip_reason} · skipping candidate (1 skipped)",
                                            "Hatz · checking up to 1 candidate"])

    def test_successful_recheck_clears_timeout_for_that_profile_and_role(self):
        for roles in (("Recruiter",), ("Recruiter", "Software")):
            with self.subTest(roles=roles):
                search = Mock()
                first, duplicate = [{"href": TODD}], [{"href": TODD + "?trk=duplicate"}]
                search.iter_profile_batches.side_effect = (
                    [[first, duplicate]] if len(roles) == 1 else [[first], [duplicate]]
                )
                hatz = Mock()
                hatz.verify_company_profile.side_effect = [HatzTransientProfileMatchError("ReadTimeout"), None]
                options = CompanySearch("Acme", roles)
                if len(roles) == 1:
                    self.assertEqual(discover_profiles(search, hatz, options), [])
                else:
                    with self.assertRaisesRegex(HatzProfileMatchError, "People search incomplete"):
                        discover_profiles(search, hatz, options)
                self.assertEqual(hatz.verify_company_profile.call_count, 2)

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

    def test_cli_find_all_signals_the_search_worker_on_ctrl_c(self):
        callbacks = []

        async def interrupt_search(*args, stop_check):
            callbacks.append(stop_check)
            self.assertFalse(stop_check())
            signal.raise_signal(signal.SIGINT)
            await asyncio.sleep(0)

        with TemporaryDirectory() as directory, patch.dict(os.environ, {"HATZ_API_KEY": "test"}), patch(
            "linkedin_follower.hatz.HatzAdapter", return_value=Mock(aclose=AsyncMock())
        ), patch("linkedin_follower.cli.asyncio.to_thread", side_effect=interrupt_search):
            path = Path(directory) / "company-search.csv"
            path.write_text("previous results\n", encoding="utf-8")
            code = main(["--company", "Acme", "--role", "recruiter", "--find-all", "--state-dir", directory, "--dry-run"])
            self.assertEqual((code, path.read_text(encoding="utf-8")), (130, "previous results\n"))

        self.assertEqual(len(callbacks), 1)
        self.assertTrue(callbacks[0]())

    def test_dry_run_keeps_previous_csv_when_a_timeout_leaves_no_verified_matches(self):
        with TemporaryDirectory() as directory, patch.dict(os.environ, {"HATZ_API_KEY": "test"}), patch.object(
            SearchScraper, "iter_profile_batches", return_value=[[{"href": TODD}, {"href": AMBER}]]
        ), patch("linkedin_follower.hatz.rq.post") as post:
            rejected = Mock()
            rejected.json.return_value = {"choices": [{"message": {"content": "null"}}]}
            post.side_effect = [rejected, ReadTimeout()]
            path = Path(directory) / "company-search.csv"
            path.write_text("previous results\n", encoding="utf-8")
            with self.assertLogs("linkedin_follower.cli", "ERROR") as logs:
                code = main(["--company", "Acme", "--role", "recruiter", "--state-dir", directory, "--dry-run"])

            self.assertEqual((code, path.read_text(encoding="utf-8")), (1, "previous results\n"))
            self.assertIn("People search incomplete: Hatz", logs.output[0])

    def test_cli_company_selection_and_mutually_exclusive_workbook_input(self):
        for platform in ("linkedin", "instagram", "twitter", "facebook", "all"):
            with self.subTest(platform=platform):
                args = parse_args(["--company", "Acme", "--role", "recruiter", "--platform", platform])
                self.assertEqual(args.company_search.platform, platform)
        with self.assertRaises(SystemExit):
            parse_args(["--company", "Acme", "--role", "recruiter", "--input", "data.xlsx"])

    def test_company_search_on_instagram_uses_only_the_instagram_adapter(self):
        url = "https://www.instagram.com/todd/"
        search, hatz = Mock(), Mock()
        search.iter_profile_batches.return_value = [[{"href": url}]]
        hatz.verify_company_profile.return_value = ("Todd", "Recruiter")
        options = CompanySearch("Acme", ("Recruiter",), platform="instagram")
        self.assertEqual(discover_profiles(search, hatz, options), [
            DiscoveredProfile("Todd", "Acme", "Recruiter", url, "instagram"),
        ])
        search.iter_profile_batches.assert_called_once_with(
            'site:instagram.com "Acme" "Recruiter"', platform=INSTAGRAM, max_results=50,
        )
        hatz.verify_company_profile.assert_called_once_with({"href": url}, "Acme", "Recruiter", "",
                                                          platform=INSTAGRAM)

    def test_company_search_all_checks_every_registered_platform_for_the_matched_person(self):
        instagram = "https://www.instagram.com/todd/"
        twitter = "https://x.com/todd/"
        facebook = "https://www.facebook.com/todd/"
        extra = "https://example.test/todd/"
        adapter = SimpleNamespace(key="extra", name="Extra", discovery_site="example.test",
                                  search_query=lambda name, organization: f"example {name} {organization}",
                                  profile_url=lambda url: extra if url == extra else None)
        search, hatz = Mock(), Mock()
        search.iter_profile_batches.side_effect = [
            [[{"href": url}]] for url in (TODD, instagram, twitter, facebook, extra)
        ]
        hatz.verify_company_profile.return_value = ("Todd", "Recruiter")
        hatz.chud_ai.side_effect = [instagram, twitter, facebook, extra]
        with patch.dict(PLATFORMS, {"extra": adapter}):
            options = CompanySearch("Acme", ("Recruiter",), limit=1, platform="all")
            self.assertEqual(discover_profiles(search, hatz, options), [
                DiscoveredProfile("Todd", "Acme", "Recruiter", TODD),
                DiscoveredProfile("Todd", "Acme", "Recruiter", instagram, "instagram", f"linkedin:{TODD}"),
                DiscoveredProfile("Todd", "Acme", "Recruiter", twitter, "twitter", f"linkedin:{TODD}"),
                DiscoveredProfile("Todd", "Acme", "Recruiter", facebook, "facebook", f"linkedin:{TODD}"),
                DiscoveredProfile("Todd", "Acme", "Recruiter", extra, "extra", f"linkedin:{TODD}"),
            ])
        self.assertEqual([call.kwargs["platform"] for call in search.iter_profile_batches.call_args_list],
                         [LINKEDIN, INSTAGRAM, TWITTER, FACEBOOK, adapter])

    def test_cross_platform_match_uses_identity_evidence_instead_of_company_membership(self):
        wrong_name = {"href": "https://www.instagram.com/morgan/", "title": "Morgan"}
        correct = {"href": "https://www.instagram.com/todd/", "title": "Todd, Toronto"}
        candidates = [wrong_name, correct]
        search, hatz = Mock(), Mock()

        def batches(query, stop_check=None, *, platform, max_results=5):
            if platform is LINKEDIN and max_results == 50:
                return [[{"href": TODD}]]
            if platform is INSTAGRAM and max_results == 5:
                return [candidates]
            return []

        search.iter_profile_batches.side_effect = batches
        hatz.verify_company_profile.return_value = ("Todd", "Senior Recruiter")
        hatz.chud_ai.return_value = correct["href"]
        options = CompanySearch("Acme", ("Senior Recruiter",), "Toronto", 1, "all")
        self.assertEqual(discover_profiles(search, hatz, options), [
            DiscoveredProfile("Todd", "Acme", "Senior Recruiter", TODD),
            DiscoveredProfile("Todd", "Acme", "Senior Recruiter", correct["href"], "instagram", f"linkedin:{TODD}"),
        ])
        hatz.verify_company_profile.assert_called_once_with(
            {"href": TODD}, "Acme", "Senior Recruiter", "Toronto", platform=LINKEDIN,
        )
        hatz.chud_ai.assert_called_once_with(
            candidates, "Todd", "Acme", info="Senior Recruiter Toronto", platform=INSTAGRAM,
        )

    def test_all_limit_counts_distinct_seed_profiles_even_when_names_and_titles_match(self):
        other_todd = "https://www.linkedin.com/in/other-todd/"
        instagram = "https://www.instagram.com/todd/"
        search, hatz = Mock(), Mock()
        search.iter_profile_batches.side_effect = lambda query, stop_check=None, *, platform, **kwargs: (
            iter([[{"href": TODD}, {"href": other_todd}, {"href": AMBER}]]) if platform is LINKEDIN
            else iter([[{"href": instagram}]])
        )
        hatz.verify_company_profile.return_value = ("Todd", "Recruiter")
        hatz.chud_ai.return_value = instagram
        options = CompanySearch("Acme", ("Recruiter",), limit=2, platform="all")
        self.assertEqual([profile.url for profile in discover_profiles(search, hatz, options)],
                         [TODD, instagram, other_todd])
        self.assertNotIn(AMBER, [call.args[0]["href"] for call in hatz.verify_company_profile.call_args_list])

    def test_reverse_link_frees_a_people_slot_for_the_next_person(self):
        instagram = "https://www.instagram.com/todd/"
        search, hatz = Mock(), Mock()

        def batches(query, stop_check=None, *, platform, max_results=5):
            if max_results == 50:
                urls = [TODD, AMBER] if platform is LINKEDIN else [instagram]
            elif platform is LINKEDIN:
                urls = [TODD]
            else:
                urls = []
            return [[{"href": url} for url in urls]] if urls else []

        search.iter_profile_batches.side_effect = batches
        hatz.verify_company_profile.side_effect = lambda candidate, *args, **kwargs: (
            "Amber" if candidate["href"] == AMBER else "Todd", "Recruiter"
        )
        hatz.chud_ai.side_effect = lambda candidates, *args, **kwargs: (
            candidates[0]["href"] if candidates else None
        )
        options = CompanySearch("Acme", ("Recruiter",), limit=2, platform="all")
        profiles = discover_profiles(search, hatz, options)
        self.assertEqual([profile.url for profile in profiles], [TODD, instagram, AMBER])
        self.assertEqual(profiles[0].person_key, profiles[1].person_key)
        self.assertNotEqual(profiles[0].person_key, profiles[2].person_key)
