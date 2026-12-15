from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import Mock

from linkedin_follower.account_search import (
    MAX_ACCOUNT_SEARCH_PEOPLE, AccountPerson, AccountSearch, discover_account_profiles, find_account_profile,
)
from linkedin_follower.discovery import DiscoveredProfile
from linkedin_follower.hatz import HatzAdapter, HatzProfileMatchError, HatzTransientProfileMatchError
from linkedin_follower.platforms import FACEBOOK, INSTAGRAM, LINKEDIN, PLATFORMS

TODD_LINKEDIN = "https://www.linkedin.com/in/todd/"
TODD_INSTAGRAM = "https://www.instagram.com/todd/"
TODD_TWITTER = "https://x.com/todd/"
TODD_FACEBOOK = "https://www.facebook.com/todd/"
AMBER_LINKEDIN = "https://www.linkedin.com/in/amber/"
AMBER_INSTAGRAM = "https://www.instagram.com/amber/"
AMBER_TWITTER = "https://x.com/amber/"
AMBER_FACEBOOK = "https://www.facebook.com/amber/"
URLS = {
    "todd": {
        "linkedin": TODD_LINKEDIN,
        "instagram": TODD_INSTAGRAM,
        "twitter": TODD_TWITTER,
        "facebook": TODD_FACEBOOK,
    },
    "amber": {
        "linkedin": AMBER_LINKEDIN,
        "instagram": AMBER_INSTAGRAM,
        "twitter": AMBER_TWITTER,
        "facebook": AMBER_FACEBOOK,
    },
}


class TestAccountSearchModels(TestCase):
    def test_account_search_strips_fields_and_deduplicates_exact_people(self):
        person = AccountPerson("  Amber Hawker  ", "  Cognition  ", "  DevRel  ")
        self.assertEqual(person, AccountPerson("Amber Hawker", "Cognition", "DevRel"))
        search = AccountSearch((person, person, AccountPerson("Todd")))
        self.assertEqual(search.people, (person, AccountPerson("Todd")))
        self.assertEqual(person.context, "Cognition DevRel")

    def test_account_search_validation_rejects_blank_and_oversized_input(self):
        with self.assertRaisesRegex(ValueError, "needs a name"):
            AccountPerson(" ")
        with self.assertRaisesRegex(ValueError, "at least one person"):
            AccountSearch(())
        with self.assertRaisesRegex(ValueError, "up to 20 people"):
            AccountSearch(tuple(AccountPerson(f"Person {index}") for index in range(MAX_ACCOUNT_SEARCH_PEOPLE + 1)))
        with self.assertRaisesRegex(ValueError, "supported search platform"):
            AccountSearch((AccountPerson("Amber"),), "mastodon")


class TestAccountLookup(TestCase):
    def test_find_account_profile_searches_with_optional_context_and_returns_a_candidate_url(self):
        person = AccountPerson("Amber Hawker", "Cognition", "developer relations")
        candidates = [
            {"href": "https://www.instagram.com/not-amber/"},
            {"href": "https://www.instagram.com/amber/?hl=en"},
        ]
        search = Mock()
        search.iter_profile_batches.return_value = [candidates]
        hatz = Mock()
        hatz.choose_account_profile.return_value = "https://www.instagram.com/amber/"

        lookup = find_account_profile(search, hatz, INSTAGRAM, person, lambda: False)

        self.assertEqual(lookup.url, TODD_INSTAGRAM.replace("todd", "amber"))
        self.assertEqual((lookup.searched, lookup.rejected, lookup.incomplete), (2, 1, False))
        query = search.iter_profile_batches.call_args.args[0]
        self.assertIn("Amber Hawker", query)
        self.assertIn("Cognition developer relations", query)
        hatz.choose_account_profile.assert_called_once_with(candidates, person, platform=INSTAGRAM)

    def test_choose_account_profile_uses_the_same_strict_url_extraction(self):
        hatz = HatzAdapter.__new__(HatzAdapter)
        candidates = [
            {"href": TODD_LINKEDIN, "title": "Todd | LinkedIn", "body": "Todd, recruiter at Acme"},
            {"href": AMBER_LINKEDIN, "title": "Amber | LinkedIn", "body": "Amber is on LinkedIn"},
        ]
        person = AccountPerson("Todd", "Acme", "recruiter")
        for answer, expected in (
            (TODD_LINKEDIN, TODD_LINKEDIN),
            (f"Analysis: Todd matches.\nSelected URL: {TODD_LINKEDIN}", TODD_LINKEDIN),
            (f"The two possible profiles are {TODD_LINKEDIN} and {AMBER_LINKEDIN}.", None),
            ("none", None),
        ):
            with self.subTest(answer=answer):
                hatz._profile_match = Mock(return_value=answer)
                self.assertEqual(hatz.choose_account_profile(candidates, person, platform=LINKEDIN), expected)
        prompt = hatz._profile_match.call_args.args[0]
        self.assertIn("supporting evidence, not required fields", prompt)
        self.assertIn("Personal social profiles often omit employer", prompt)
        self.assertIn("multiple plausible candidates", prompt)
        self.assertIn('"company": "Acme"', hatz._profile_match.call_args.args[1])


    def test_identity_match_requires_visible_supporting_evidence(self):
        hatz = HatzAdapter.__new__(HatzAdapter)
        candidates = [{"href": TODD_LINKEDIN, "title": "Todd | LinkedIn", "body": "Todd is on LinkedIn"}]
        person = AccountPerson("Todd", "Acme", "recruiter")
        hatz._profile_match = Mock(return_value=TODD_LINKEDIN)

        self.assertIsNone(hatz.choose_account_profile(candidates, person, platform=LINKEDIN))

        candidates[0]["body"] = "Todd, recruiter at Acme"
        self.assertEqual(hatz.choose_account_profile(candidates, person, platform=LINKEDIN), TODD_LINKEDIN)

        candidates.append({
            "href": "https://www.linkedin.com/in/todd-two/",
            "title": "Todd | LinkedIn",
            "body": "Todd, recruiter at Acme",
        })
        self.assertIsNone(hatz.choose_account_profile(candidates, person, platform=LINKEDIN))


    def test_identity_match_merges_duplicate_result_evidence(self):
        hatz = HatzAdapter.__new__(HatzAdapter)
        candidates = [
            {"href": TODD_LINKEDIN, "title": "Todd | LinkedIn", "body": "Todd is on LinkedIn"},
            {"href": f"{TODD_LINKEDIN}?trk=search", "title": "Todd | LinkedIn", "body": "Todd, recruiter at Acme"},
        ]
        person = AccountPerson("Todd", "Acme", "recruiter")
        hatz._profile_match = Mock(return_value=TODD_LINKEDIN)

        self.assertEqual(hatz.choose_account_profile(candidates, person, platform=LINKEDIN), TODD_LINKEDIN)
        prompt_results = hatz._profile_match.call_args.args[1]
        self.assertIn("[1] Title:", prompt_results)
        self.assertNotIn("[2] Title:", prompt_results)
        self.assertIn("Todd is on LinkedIn\nTodd, recruiter at Acme", prompt_results)


    def test_unrelated_coworkers_do_not_make_a_named_match_ambiguous(self):
        hatz = HatzAdapter.__new__(HatzAdapter)
        candidates = [
            {"href": TODD_LINKEDIN, "title": "Todd | LinkedIn", "body": "Todd, recruiter at Acme"},
            {"href": AMBER_LINKEDIN, "title": "Amber | LinkedIn", "body": "Amber, recruiter at Acme"},
        ]
        person = AccountPerson("Todd", "Acme", "recruiter")
        hatz._profile_match = Mock(return_value=TODD_LINKEDIN)

        self.assertEqual(hatz.choose_account_profile(candidates, person, platform=LINKEDIN), TODD_LINKEDIN)



    def test_identity_name_match_allows_middle_names(self):
        hatz = HatzAdapter.__new__(HatzAdapter)
        linkedin = "https://www.linkedin.com/in/jmsmith/"
        candidates = [{"href": linkedin, "title": "Jane M. Smith | LinkedIn", "body": "Jane M. Smith at Acme"}]
        person = AccountPerson("Jane Smith", "Acme")
        hatz._profile_match = Mock(return_value=linkedin)

        self.assertEqual(hatz.choose_account_profile(candidates, person, platform=LINKEDIN), linkedin)


    def test_identity_match_preserves_name_evidence_from_profile_aliases(self):
        hatz = HatzAdapter.__new__(HatzAdapter)
        numeric = "https://www.facebook.com/profile.php?id=123"
        candidates = [
            {"href": numeric, "title": "Facebook profile", "body": "Engineer at Acme"},
            {"href": "https://www.facebook.com/people/johnsmith/123", "title": "Facebook profile", "body": "Engineer"},
        ]
        person = AccountPerson("John Smith", "Acme")
        hatz._profile_match = Mock(return_value=numeric)

        self.assertEqual(hatz.choose_account_profile(candidates, person, platform=FACEBOOK), numeric)
        self.assertIn("https://www.facebook.com/people/johnsmith/123", hatz._profile_match.call_args.args[1])


    def test_contradicted_namesakes_do_not_block_a_company_match(self):
        hatz = HatzAdapter.__new__(HatzAdapter)
        other_todd = "https://www.linkedin.com/in/todd-two/"
        candidates = [
            {"href": TODD_LINKEDIN, "title": "Todd | LinkedIn", "body": "Todd, recruiter at Acme"},
            {"href": other_todd, "title": "Todd | LinkedIn", "body": "Todd, recruiter at OtherCo"},
        ]
        person = AccountPerson("Todd", "Acme", "recruiter")
        hatz._profile_match = Mock(return_value=TODD_LINKEDIN)

        self.assertEqual(hatz.choose_account_profile(candidates, person, platform=LINKEDIN), TODD_LINKEDIN)


    def test_identity_name_match_does_not_span_candidate_fields(self):
        hatz = HatzAdapter.__new__(HatzAdapter)
        candidates = [{"href": TODD_LINKEDIN, "title": "Jane Doe", "body": "John Smith at Acme"}]
        person = AccountPerson("Jane Smith", "Acme")
        hatz._profile_match = Mock(return_value=TODD_LINKEDIN)

        self.assertIsNone(hatz.choose_account_profile(candidates, person, platform=LINKEDIN))


    def test_exact_middle_name_takes_precedence_over_other_middle_names(self):
        hatz = HatzAdapter.__new__(HatzAdapter)
        correct = "https://www.linkedin.com/in/jane-marie-smith/"
        other = "https://www.linkedin.com/in/jane-anne-smith/"
        candidates = [
            {"href": correct, "title": "Jane Marie Smith | LinkedIn", "body": "Jane Marie Smith at Acme"},
            {"href": other, "title": "Jane Anne Smith | LinkedIn", "body": "Jane Anne Smith at Acme"},
        ]
        person = AccountPerson("Jane Marie Smith", "Acme")
        hatz._profile_match = Mock(return_value=correct)

        self.assertEqual(hatz.choose_account_profile(candidates, person, platform=LINKEDIN), correct)


    def test_accented_name_does_not_match_a_longer_name(self):
        hatz = HatzAdapter.__new__(HatzAdapter)
        candidates = [{"href": TODD_LINKEDIN, "title": "Joséphine | LinkedIn", "body": "Joséphine at Acme"}]
        person = AccountPerson("José", "Acme")
        hatz._profile_match = Mock(return_value=TODD_LINKEDIN)

        self.assertIsNone(hatz.choose_account_profile(candidates, person, platform=LINKEDIN))

    def test_short_employer_names_count_as_exact_evidence(self):
        hatz = HatzAdapter.__new__(HatzAdapter)
        candidates = [{"href": TODD_LINKEDIN, "title": "Todd | LinkedIn", "body": "Todd at EY"}]
        person = AccountPerson("Todd", "EY")
        hatz._profile_match = Mock(return_value=TODD_LINKEDIN)

        self.assertEqual(hatz.choose_account_profile(candidates, person, platform=LINKEDIN), TODD_LINKEDIN)


    def test_employer_evidence_matches_unspaced_non_latin_snippets(self):
        hatz = HatzAdapter.__new__(HatzAdapter)
        candidates = [{"href": TODD_LINKEDIN, "title": "Todd | LinkedIn", "body": "Todd在Cognition工作"}]
        person = AccountPerson("Todd", "Cognition")
        hatz._profile_match = Mock(return_value=TODD_LINKEDIN)

        self.assertEqual(hatz.choose_account_profile(candidates, person, platform=LINKEDIN), TODD_LINKEDIN)

        candidates[0]["body"] = "Todd uses a keyboard"
        person = AccountPerson("Todd", "EY")
        self.assertIsNone(hatz.choose_account_profile(candidates, person, platform=LINKEDIN))

    def test_find_account_profile_falls_back_to_a_name_only_query(self):
        person = AccountPerson("Amber Hawker", "Cognition", "developer relations")
        contextual = INSTAGRAM.search_query(person.name, person.context)
        bare = INSTAGRAM.search_query(person.name, "").strip()
        search = Mock()

        def batches(query, stop_check=None, *, platform, **kwargs):
            return [[{"href": TODD_INSTAGRAM}]] if query == bare else []

        search.iter_profile_batches.side_effect = batches
        hatz = Mock()
        hatz.choose_account_profile.return_value = TODD_INSTAGRAM

        lookup = find_account_profile(search, hatz, INSTAGRAM, person, lambda: False)

        self.assertEqual(lookup.url, TODD_INSTAGRAM)
        self.assertEqual(
            [call.args[0] for call in search.iter_profile_batches.call_args_list],
            [contextual, bare],
        )


class TestDiscoverAccountProfiles(IsolatedAsyncioTestCase):
    async def test_discovers_every_platform_for_each_person_and_keeps_input_order(self):
        searches = []

        class FakeSearch:
            def __init__(self):
                self.queries = []
                searches.append(self)

            def iter_profile_batches(self, query, stopped, *, platform, **kwargs):
                self.queries.append((query, platform.key))
                person_slug = query.split()[1].lower()
                return [[{"href": URLS[person_slug][platform.key]}]]

        def choose(candidates, person, *, platform):
            return candidates[0]["href"]

        hatz = Mock()
        hatz.choose_account_profile.side_effect = choose
        people = (AccountPerson("Todd", "Acme"), AccountPerson("Amber", "", "robotics"))
        progress = Mock()

        matches = await discover_account_profiles(
            hatz, AccountSearch(people), search_factory=FakeSearch, progress=progress,
        )

        expected = [
            DiscoveredProfile("Todd", "Acme", "", URLS["todd"][platform], platform, "account:0")
            for platform in PLATFORMS
        ] + [
            DiscoveredProfile("Amber", "", "", URLS["amber"][platform], platform, "account:1", info="robotics")
            for platform in PLATFORMS
        ]
        self.assertEqual(matches, expected)
        self.assertEqual(len(searches), 8)
        self.assertTrue(all(len(search.queries) == 1 for search in searches))
        self.assertEqual(
            sorted(platform for search in searches for _, platform in search.queries),
            sorted(key for key in PLATFORMS for _ in range(2)),
        )
        self.assertTrue(any(
            "robotics" in query for search in searches for query, _ in search.queries
        ))
        self.assertEqual(progress.call_count, 8)
        final = progress.call_args.args
        self.assertEqual((final[0], len(final[1]), final[2]), (8, 8, 0))

    async def test_discovers_only_the_selected_platform(self):
        class FakeSearch:
            def iter_profile_batches(self, query, stopped, *, platform, **kwargs):
                return [[{"href": TODD_INSTAGRAM}]]

        hatz = Mock()
        hatz.choose_account_profile.return_value = TODD_INSTAGRAM
        matches = await discover_account_profiles(
            hatz, AccountSearch((AccountPerson("Todd"),), "instagram"), search_factory=FakeSearch,
        )
        self.assertEqual(matches, [
            DiscoveredProfile("Todd", "", "", TODD_INSTAGRAM, "instagram", "account:0"),
        ])

    async def test_transient_hatz_failure_is_an_error_when_no_accounts_were_verified(self):
        class FakeSearch:
            def iter_profile_batches(self, query, stopped, *, platform, **kwargs):
                return [[{"href": TODD_LINKEDIN}]]

        hatz = Mock()
        hatz.choose_account_profile.side_effect = HatzTransientProfileMatchError("ReadTimeout")
        with self.assertRaisesRegex(HatzProfileMatchError, "Account search incomplete"):
            await discover_account_profiles(
                hatz, AccountSearch((AccountPerson("Todd"),), "linkedin"), search_factory=FakeSearch,
            )

    async def test_fatal_hatz_failure_propagates_after_running_lookups_finish(self):
        class FakeSearch:
            def iter_profile_batches(self, query, stopped, *, platform, **kwargs):
                return [[{"href": TODD_LINKEDIN}]]

        hatz = Mock()
        hatz.choose_account_profile.side_effect = HatzProfileMatchError("bad key")
        with self.assertRaisesRegex(HatzProfileMatchError, "bad key"):
            await discover_account_profiles(
                hatz, AccountSearch((AccountPerson("Todd"),), "linkedin"), search_factory=FakeSearch,
            )

    async def test_duplicate_account_urls_are_returned_once_in_input_order(self):
        people = (AccountPerson("Todd", "Acme"), AccountPerson("Todd", "", "engineer"))
        searches = []

        class FakeSearch:
            def __init__(self):
                searches.append(self)

            def iter_profile_batches(self, query, stopped, *, platform, **kwargs):
                return [[{"href": TODD_LINKEDIN}]]

        hatz = Mock()
        hatz.choose_account_profile.return_value = TODD_LINKEDIN
        matches = await discover_account_profiles(
            hatz, AccountSearch(people, "linkedin"), search_factory=FakeSearch,
        )
        self.assertEqual(len(searches), 2)
        self.assertEqual(matches, [
            DiscoveredProfile("Todd", "Acme", "", TODD_LINKEDIN, "linkedin", "account:0"),
        ])
