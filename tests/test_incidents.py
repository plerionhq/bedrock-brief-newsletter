"""
Regression tests for the failures that actually reached production.

Each test names the incident it reproduces. They fail against the code as it
was before the fix, which is the only reason to keep them.
"""

import contextlib
import io
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import harness  # noqa: E402


def _now():
    """S3 returns an aware datetime; sections are written during the run."""
    return datetime.now(timezone.utc)
from botocore.exceptions import ClientError  # noqa: E402

intro = harness.load("generate_introduction")
quarry = harness.load("generate_the_quarry")
fresh_cut = harness.load("generate_fresh_cut")
assemble = harness.load("assemble_newsletter")
publish = harness.load("publish_ghost_post")


class Response:
    def __init__(self, url, text="<html></html>", status=200, payload=None):
        self.url = url
        self.text = text
        self.content = text.encode()
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise harness.REQUESTS.exceptions.RequestException(str(self.status_code))


def search_payload(links):
    return {"organic_results": [{"link": u, "title": f"search title {i}"}
                                for i, u in enumerate(links)]}


class SearchStub:
    """Stands in for requests.get across both the search API and article hosts."""

    def __init__(self, links, failing=()):
        self.links = links
        self.failing = set(failing)
        self.fetched = []

    def __call__(self, url, **kwargs):
        if "searchapi.io" in url:
            return Response(url, payload=search_payload(self.links))
        self.fetched.append(url)
        if url in self.failing:
            raise harness.REQUESTS.exceptions.RequestException("Read timed out")
        # Article hosts redirect from the Google link to the real URL.
        return Response(url.replace("https://www.google.com/goto?url=", "https://real."))


class IntroductionArticleFetch(unittest.TestCase):
    """2026-08-26 and 2026-09-02: one stalled host timed out the whole section."""

    def setUp(self):
        self._get = harness.REQUESTS.get
        self._key = intro.SEARCH_API_KEY
        intro.SEARCH_API_KEY = "test-key"

    def tearDown(self):
        harness.REQUESTS.get = self._get
        intro.SEARCH_API_KEY = self._key

    def test_one_dead_host_does_not_lose_the_section(self):
        links = [f"https://host{i}.example/a" for i in range(8)]
        stub = SearchStub(links, failing={links[0], links[3]})
        harness.REQUESTS.get = stub

        articles = intro.get_news_articles()

        self.assertEqual(len(articles), intro.MAX_ARTICLES)
        self.assertNotIn(links[0], [a["link"] for a in articles])
        self.assertEqual(len(stub.fetched), 8, "all candidates must be attempted")

    def test_every_candidate_failing_yields_nothing_rather_than_hanging(self):
        links = [f"https://host{i}.example/a" for i in range(8)]
        harness.REQUESTS.get = SearchStub(links, failing=set(links))
        self.assertEqual(intro.get_news_articles(), [])

    def test_article_fetch_is_bounded(self):
        """An unbounded fetch is what let one host consume the whole budget."""
        seen = {}

        def capture(url, **kwargs):
            seen[url] = kwargs
            return Response(url, payload=search_payload(["https://a.example/x"]))

        harness.REQUESTS.get = capture
        intro.fetch_article_html("https://a.example/x")
        self.assertEqual(seen["https://a.example/x"]["timeout"], intro.ARTICLE_TIMEOUT_SECONDS)

    def test_search_call_is_bounded(self):
        seen = {}

        def capture(url, **kwargs):
            seen.update(kwargs)
            return Response(url, payload=search_payload([]))

        harness.REQUESTS.get = capture
        intro.fetch_aws_ai_news("k")
        self.assertEqual(seen["timeout"], intro.SEARCH_TIMEOUT_SECONDS)


class IntroductionLinks(unittest.TestCase):
    """Published 2026-09-03 draft linked to google.com/goto redirectors."""

    def setUp(self):
        self._get = harness.REQUESTS.get
        self._key = intro.SEARCH_API_KEY
        intro.SEARCH_API_KEY = "test-key"

    def tearDown(self):
        harness.REQUESTS.get = self._get
        intro.SEARCH_API_KEY = self._key

    def test_link_is_the_resolved_url_not_the_redirector(self):
        links = [f"https://www.google.com/goto?url=OPAQUE{i}" for i in range(8)]
        harness.REQUESTS.get = SearchStub(links)

        articles = intro.get_news_articles()

        self.assertTrue(articles)
        for article in articles:
            self.assertNotIn("google.com/goto", article["link"])
            self.assertTrue(article["link"].startswith("https://real."))

    def test_parser_is_given_the_resolved_url(self):
        """Article() built with the redirector resolves canonical links wrongly."""
        harness.ARTICLE.parsed.clear()
        intro.parse_article("https://real.host/story", "<html></html>")
        self.assertEqual(harness.ARTICLE.parsed[0][0], "https://real.host/story")

    def test_parser_does_not_fetch_images(self):
        """parse() otherwise requests every candidate image, 5s each, uncapped."""
        harness.ARTICLE.parsed.clear()
        intro.parse_article("https://real.host/story", "<html></html>")
        self.assertIs(harness.ARTICLE.parsed[0][1]["fetch_images"], False)


class IntroductionDeadlines(unittest.TestCase):
    """The optional image stage must never cost the section."""

    def test_refuses_bedrock_call_it_cannot_finish(self):
        original = intro.get_news_articles
        intro.get_news_articles = lambda: [{"title": "t", "text": "x", "link": "u"}]
        try:
            with self.assertRaises(Exception) as ctx:
                intro.generate_introduction(
                    datetime.now(timezone.utc),
                    seconds_left=lambda: intro.BEDROCK_STAGE_BUDGET_SECONDS - 1,
                )
            self.assertIn("too little", str(ctx.exception))
        finally:
            intro.get_news_articles = original

    def test_proceeds_when_budget_is_sufficient(self):
        original_articles = intro.get_news_articles
        original_send = intro.send_to_bedrock
        intro.get_news_articles = lambda: [{"title": "t", "text": "x", "link": "u"}]
        intro.send_to_bedrock = lambda articles: "the introduction"
        try:
            result = intro.generate_introduction(
                datetime.now(timezone.utc),
                seconds_left=lambda: intro.BEDROCK_STAGE_BUDGET_SECONDS + 1,
            )
            self.assertEqual(result, "the introduction")
        finally:
            intro.get_news_articles = original_articles
            intro.send_to_bedrock = original_send

    def _image_model_calls(self, seconds_left):
        """Count Bedrock calls the image stage makes, not just what it returns.

        Asserting only on the return value passes even with the guard removed,
        because a failed attempt also returns None.
        """
        before = len(harness.BOTO3._clients)
        key = intro.generate_feature_image_and_upload(
            "a prompt", "bucket", "base", seconds_left=seconds_left
        )
        calls = sum(
            len([c for c in rec.calls if c[0] == "invoke_model"])
            for rec in harness.BOTO3._clients[before:]
        )
        return key, calls

    def test_image_attempts_stop_when_time_runs_out(self):
        key, calls = self._image_model_calls(lambda: intro.IMAGE_ATTEMPT_SECONDS - 1)
        self.assertIsNone(key)
        self.assertEqual(calls, 0, "must not call Bedrock when out of time")

    def test_image_is_attempted_when_time_allows(self):
        """Guards the other direction: the stage must not be dead code."""
        _, calls = self._image_model_calls(lambda: intro.IMAGE_ATTEMPT_SECONDS * 10)
        self.assertGreater(calls, 0, "image stage never ran with budget to spare")


class AssemblePartialIssue(unittest.TestCase):
    """A section failing cleanly must not publish a newsletter with a hole."""

    def _s3_with(self, present):
        def get_object(Bucket, Key):
            if Key not in present:
                raise ClientError(
                    {"Error": {"Code": "NoSuchKey", "Message": "missing"}}, "GetObject"
                )
            return {"Body": io.BytesIO(present[Key].encode()), "LastModified": _now()}

        assemble._s3.responses["get_object"] = get_object

    def test_missing_introduction_raises_instead_of_shipping_a_hole(self):
        self._s3_with({
            "fresh_cut_2026-09-09.md": "FRESH",
            "the_quarry_2026-09-09.md": "QUARRY",
            "core_sample_2026-09-09.md": "CORE",
        })
        with self.assertRaises(Exception) as ctx:
            assemble.assemble_newsletter("bucket", "2026-09-09")
        self.assertIn("introduction", str(ctx.exception))

    def test_empty_section_counts_as_missing(self):
        self._s3_with({
            "introduction_2026-09-09.md": "   \n ",
            "fresh_cut_2026-09-09.md": "FRESH",
            "the_quarry_2026-09-09.md": "QUARRY",
            "core_sample_2026-09-09.md": "CORE",
        })
        with self.assertRaises(Exception):
            assemble.assemble_newsletter("bucket", "2026-09-09")

    def test_complete_issue_assembles_in_order(self):
        self._s3_with({
            "introduction_2026-09-09.md": "INTRO",
            "fresh_cut_2026-09-09.md": "FRESH",
            "the_quarry_2026-09-09.md": "QUARRY",
            "core_sample_2026-09-09.md": "CORE",
        })
        out = assemble.assemble_newsletter("bucket", "2026-09-09")
        self.assertEqual(out, "INTRO\nFRESH\nQUARRY\nCORE")


class QuarryFeaturedPost(unittest.TestCase):
    """Published issues showed '[Read blog →]()' and 19 bare links."""

    def _posts(self, n):
        return [
            {
                "title": f"Post {i}",
                "link": f"https://aws.example/post-{i}",
                "author": "a",
                "description": "d",
                "published_date": datetime(2026, 9, 1, tzinfo=timezone.utc),
            }
            for i in range(n)
        ]

    def setUp(self):
        self._analyze = quarry.analyze_posts_with_bedrock
        self._summary = quarry.generate_blog_summary
        self._fetch = quarry.fetch_aws_ml_blog_posts
        quarry.generate_blog_summary = lambda p: "a summary"

    def tearDown(self):
        quarry.analyze_posts_with_bedrock = self._analyze
        quarry.generate_blog_summary = self._summary
        quarry.fetch_aws_ml_blog_posts = self._fetch

    def test_featured_post_exposes_url_for_the_template(self):
        posts = self._posts(3)
        quarry.analyze_posts_with_bedrock = lambda p: posts[1]
        featured = quarry.get_featured_blog(posts)
        self.assertEqual(featured["url"], "https://aws.example/post-1")

    def test_featured_post_is_not_repeated_in_more_posts(self):
        posts = self._posts(8)
        quarry.analyze_posts_with_bedrock = lambda p: posts[1]
        quarry.fetch_aws_ml_blog_posts = lambda cutoff: posts
        content = quarry.get_the_quarry_content(datetime.now(timezone.utc))
        urls = [b["url"] for b in content["other_blogs"]]
        self.assertNotIn(content["featured_blog"]["url"], urls)

    def test_other_posts_are_capped(self):
        posts = self._posts(20)
        quarry.analyze_posts_with_bedrock = lambda p: posts[0]
        quarry.fetch_aws_ml_blog_posts = lambda cutoff: posts
        content = quarry.get_the_quarry_content(datetime.now(timezone.utc))
        self.assertEqual(len(content["other_blogs"]), quarry.MAX_OTHER_BLOGS)


class FreshCutDuplicates(unittest.TestCase):
    """The 2026-09-03 issue carried the same launch twice, back to back."""

    def test_same_launch_in_govcloud_is_dropped(self):
        first = "Anthropic's Claude Fable 5.1 now available in Amazon Bedrock"
        second = first + " in AWS GovCloud (US)"
        seen = [fresh_cut.re.sub(r"[^a-z0-9 ]", "", first.lower())]
        self.assertTrue(fresh_cut.is_duplicate_title(second, seen))

    def test_distinct_launches_for_one_service_are_kept(self):
        a = "Amazon Quick adds tool settings and MCP sync"
        b = "Amazon Quick generates custom apps from natural language"
        seen = [fresh_cut.re.sub(r"[^a-z0-9 ]", "", a.lower())]
        self.assertFalse(fresh_cut.is_duplicate_title(b, seen))

    def test_unrelated_announcements_are_kept(self):
        seen = [fresh_cut.re.sub(r"[^a-z0-9 ]", "", "AWS Config supports 60 new resource types".lower())]
        self.assertFalse(
            fresh_cut.is_duplicate_title("AWS Lambda SnapStart now supports container images", seen)
        )

    def test_first_announcement_is_never_a_duplicate(self):
        self.assertFalse(fresh_cut.is_duplicate_title("anything at all", []))

    def test_selection_actually_applies_the_dedupe(self):
        """The helper being correct is worthless if the feed loop never calls it.

        This drives fetch_aws_announcements end to end, so removing the call
        from the selection loop fails here.
        """
        base = "Anthropic's Claude Fable 5.1 now available in Amazon Bedrock"
        titles = [
            base,
            base + " in AWS GovCloud (US)",
            "Amazon Bedrock adds web search grounding for OpenAI GPT models",
            "Amazon SageMaker AI introduces notebook CI/CD manifests",
        ]
        entries = [
            type("Entry", (), {
                "title": t,
                "description": "An Amazon Bedrock AI announcement.",
                "link": f"https://aws.example/{i}",
                "published_parsed": (2026, 9, 3, 12, 0, 0, 0, 0, 0),
            })()
            for i, t in enumerate(titles)
        ]

        original_get = harness.REQUESTS.get
        original_parse = fresh_cut.feedparser.parse
        original_summary = fresh_cut.generate_announcement_summary
        harness.REQUESTS.get = lambda *a, **k: Response("rss", text="")
        fresh_cut.feedparser.parse = lambda content: type("F", (), {"entries": entries})()
        fresh_cut.generate_announcement_summary = lambda title, desc: "summary"
        try:
            got = fresh_cut.fetch_aws_announcements(
                datetime(2026, 9, 1, tzinfo=timezone.utc)
            )
        finally:
            harness.REQUESTS.get = original_get
            fresh_cut.feedparser.parse = original_parse
            fresh_cut.generate_announcement_summary = original_summary

        selected = [a["title"] for a in got]
        self.assertIn(base, selected)
        self.assertNotIn(base + " in AWS GovCloud (US)", selected)
        self.assertIn("Amazon Bedrock adds web search grounding for OpenAI GPT models", selected)


class PublishFeatureImage(unittest.TestCase):
    """The image is optional at generation, so it must be optional at publish."""

    def setUp(self):
        # Secrets come from SSM at runtime; supply a well-formed pair so the
        # JWT step does not fail for an unrelated reason.
        self._url, self._key = publish.GHOST_URL, publish.GHOST_API_KEY
        publish.GHOST_URL = "https://ghost.example"
        publish.GHOST_API_KEY = "kid123:deadbeef"

    def tearDown(self):
        publish.GHOST_URL, publish.GHOST_API_KEY = self._url, self._key
        publish._s3.errors.pop("get_object", None)
        publish._s3.responses.pop("get_object", None)

    def test_missing_image_returns_none_rather_than_raising(self):
        publish._s3.errors["get_object"] = ClientError(
            {"Error": {"Code": "NoSuchKey", "Message": "missing"}}, "GetObject"
        )
        self.assertIsNone(publish.upload_feature_image("bucket", "2026-09-09"))

    def test_ghost_rejecting_the_image_returns_none(self):
        publish._s3.responses["get_object"] = lambda **kw: {"Body": io.BytesIO(b"png")}
        original = harness.REQUESTS.post
        harness.REQUESTS.post = lambda *a, **k: Response("u", status=500)
        try:
            self.assertIsNone(publish.upload_feature_image("bucket", "2026-09-09"))
        finally:
            harness.REQUESTS.post = original

    def test_successful_upload_returns_the_ghost_url(self):
        publish._s3.responses["get_object"] = lambda **kw: {"Body": io.BytesIO(b"png")}
        original = harness.REQUESTS.post
        harness.REQUESTS.post = lambda *a, **k: Response(
            "u", status=201, payload={"images": [{"url": "https://ghost.example/i.png"}]}
        )
        try:
            self.assertEqual(
                publish.upload_feature_image("bucket", "2026-09-09"),
                "https://ghost.example/i.png",
            )
        finally:
            harness.REQUESTS.post = original




class ResolvingSearchStub:
    """Search returns redirectors only; each resolves to a mapped publisher."""

    def __init__(self, resolves, sources=None, per_page=10):
        self.resolves = resolves
        self.sources = sources or {}
        self.per_page = per_page
        self.fetched = []
        self.pages = []

    def __call__(self, url, **kwargs):
        if "searchapi.io" in url:
            page = kwargs["params"]["page"]
            self.pages.append(page)
            links = list(self.resolves)
            start = (page - 1) * self.per_page
            chunk = links[start:start + self.per_page]
            return Response(url, payload={"organic_results": [
                {"link": link, "title": f"search title {link}",
                 "source": self.sources.get(link, "Some Publisher")}
                for link in chunk
            ]})
        self.fetched.append(url)
        return Response(self.resolves[url])


class IntroductionSearchOperators(unittest.TestCase):
    """2026-09-09: the engine stopped serving any query containing site:.

    It hung for 90s then returned 503, for both -site: and site:, while the
    same query without the operator answered in seconds.
    """

    def setUp(self):
        self._get = harness.REQUESTS.get
        self._key = intro.SEARCH_API_KEY
        intro.SEARCH_API_KEY = "test-key"

    def tearDown(self):
        harness.REQUESTS.get = self._get
        intro.SEARCH_API_KEY = self._key

    def _capture(self):
        seen = {}

        def capture(url, **kwargs):
            seen.update(kwargs)
            return Response(url, payload=search_payload([]))

        harness.REQUESTS.get = capture
        return seen

    def test_the_query_actually_sent_has_no_site_operator(self):
        seen = self._capture()
        intro.fetch_aws_ai_news("k")
        self.assertNotIn("site:", seen["params"]["q"])

    def test_the_query_still_asks_about_aws_ai(self):
        seen = self._capture()
        intro.fetch_aws_ai_news("k")
        self.assertIn("aws", seen["params"]["q"].lower())
        self.assertIn("ai", seen["params"]["q"].lower())

    def test_pages_are_requested_because_num_is_ignored(self):
        seen = self._capture()
        intro.fetch_aws_ai_news("k", 3)
        self.assertEqual(seen["params"]["page"], 3)
        self.assertNotIn("num", seen["params"])

    def test_the_loop_walks_pages_when_a_page_is_mostly_excluded(self):
        """Measured, 15 of 20 results are AWS's own blog, so one page is thin."""
        resolves = {f"https://www.google.com/goto?url=R{i}": f"https://pub{i}.example/a"
                    for i in range(30)}
        # Only every fifth result is a publisher we keep.
        sources = {link: ("CNBC" if i % 5 == 0 else "Amazon Web Services (AWS)")
                   for i, link in enumerate(resolves)}
        stub = ResolvingSearchStub(resolves, sources=sources)
        harness.REQUESTS.get = stub

        intro.get_news_articles()

        self.assertGreater(len(stub.pages), 1, "a thin page must not end the search")
        self.assertLessEqual(max(stub.pages), intro.SEARCH_PAGES_MAX)

    def test_one_full_page_is_not_followed_by_a_second(self):
        resolves = {f"https://www.google.com/goto?url=R{i}": f"https://pub{i}.example/a"
                    for i in range(30)}
        stub = ResolvingSearchStub(resolves)
        harness.REQUESTS.get = stub

        intro.get_news_articles()

        self.assertEqual(stub.pages, [1], "a full page already meets the target")

    def test_an_empty_page_stops_the_loop_instead_of_paying_for_four(self):
        stub = ResolvingSearchStub({})
        harness.REQUESTS.get = stub
        self.assertEqual(intro.get_news_articles(), [])
        self.assertEqual(stub.pages, [1])


class IntroductionPublisherExclusions(unittest.TestCase):
    """The site: query did the excluding server side. Now we do it ourselves."""

    def setUp(self):
        self._get = harness.REQUESTS.get
        self._key = intro.SEARCH_API_KEY
        intro.SEARCH_API_KEY = "test-key"

    def tearDown(self):
        harness.REQUESTS.get = self._get
        intro.SEARCH_API_KEY = self._key

    def test_excluded_publisher_is_dropped_on_the_resolved_url(self):
        """The link is a redirector, so the host is only known after the fetch."""
        resolves = {
            "https://www.google.com/goto?url=AWS": "https://aws.amazon.com/blogs/x",
            "https://www.google.com/goto?url=OK": "https://www.cnbc.com/y",
        }
        # A blank source defeats the pre-filter, so only the domain net can act.
        harness.REQUESTS.get = ResolvingSearchStub(resolves, sources={
            "https://www.google.com/goto?url=AWS": "",
            "https://www.google.com/goto?url=OK": "",
        })

        articles = intro.get_news_articles()

        hosts = [a["link"] for a in articles]
        self.assertTrue(all("amazon.com" not in h for h in hosts), hosts)
        self.assertTrue(any("cnbc.com" in h for h in hosts), hosts)

    def test_subdomains_of_an_excluded_domain_are_excluded(self):
        self.assertTrue(intro.is_excluded_domain("https://aws.amazon.com/blogs/x"))

    def test_a_domain_that_merely_ends_in_the_same_letters_is_kept(self):
        """notamazon.com must not match amazon.com."""
        self.assertFalse(intro.is_excluded_domain("https://notamazon.com/x"))

    def test_amazons_newsroom_is_excluded_too(self):
        self.assertTrue(intro.is_excluded_domain("https://www.aboutamazon.com/news/x"))

    def test_publisher_prefilter_avoids_paying_for_the_download(self):
        resolves = {
            "https://www.google.com/goto?url=AWS": "https://aws.amazon.com/blogs/x",
            "https://www.google.com/goto?url=OK": "https://www.cnbc.com/y",
        }
        stub = ResolvingSearchStub(resolves, sources={
            "https://www.google.com/goto?url=AWS": "Amazon Web Services (AWS)",
            "https://www.google.com/goto?url=OK": "CNBC",
        })
        harness.REQUESTS.get = stub

        intro.get_news_articles()

        self.assertNotIn("https://www.google.com/goto?url=AWS", stub.fetched)
        self.assertIn("https://www.google.com/goto?url=OK", stub.fetched)


class SearchKeyStaysOutOfTheLog(unittest.TestCase):
    """The key is a query parameter, and requests puts the URL in the error."""

    def setUp(self):
        self._get = harness.REQUESTS.get

    def tearDown(self):
        harness.REQUESTS.get = self._get

    def test_the_key_is_not_printed_when_the_search_fails(self):
        key = "SUPERSECRETKEY123"

        def fail(url, **kwargs):
            raise harness.REQUESTS.exceptions.RequestException(
                f"503 Server Error for url: {url}?api_key={key}"
            )

        harness.REQUESTS.get = fail
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            result = intro.fetch_aws_ai_news(key)

        self.assertIsNone(result)
        output = buffer.getvalue()
        self.assertIn("Error fetching news", output, "the failure must still be logged")
        self.assertNotIn(key, output)


class IntroductionExclusionEdges(unittest.TestCase):
    """Probed against the resolved host, which is the check that guarantees it."""

    def test_a_fully_qualified_host_is_still_excluded(self):
        """A trailing dot is legal and made the host match nothing."""
        self.assertTrue(intro.is_excluded_domain("https://aws.amazon.com./blogs/x"))

    def test_youtu_be_is_youtube(self):
        self.assertTrue(intro.is_excluded_domain("https://youtu.be/abc"))

    def test_an_excluded_name_inside_a_longer_host_is_kept(self):
        self.assertFalse(intro.is_excluded_domain("https://aws.amazon.com.evil.example/x"))

    def test_case_and_port_do_not_defeat_the_check(self):
        self.assertTrue(intro.is_excluded_domain("https://AWS.AMAZON.COM:443/x"))


class IntroductionSurvivesOddSearchData(unittest.TestCase):
    """The publisher name is third-party data, so it need not be a string."""

    def setUp(self):
        self._get = harness.REQUESTS.get
        self._key = intro.SEARCH_API_KEY
        intro.SEARCH_API_KEY = "test-key"

    def tearDown(self):
        harness.REQUESTS.get = self._get
        intro.SEARCH_API_KEY = self._key

    def test_a_structured_source_does_not_lose_the_section(self):
        """searchapi.io returning {"name": ...} must not raise past the guarantee."""
        resolves = {"https://www.google.com/goto?url=OK": "https://www.cnbc.com/y"}
        stub = ResolvingSearchStub(resolves, sources={
            "https://www.google.com/goto?url=OK": {"name": "CNBC"},
        })
        harness.REQUESTS.get = stub

        articles = intro.get_news_articles()

        self.assertTrue(articles, "an unreadable publisher name must not empty the run")
        self.assertIn("cnbc.com", articles[0]["link"])

    def test_a_missing_source_key_is_tolerated(self):
        self.assertFalse(intro.is_excluded_source(None))

    def test_the_name_check_itself_handles_a_non_string(self):
        """The caller catches, so assert the check does not need catching."""
        for odd in ({"name": "CNBC"}, ["CNBC"], 7):
            with self.subTest(source=odd):
                self.assertFalse(intro.is_excluded_source(odd))

    def test_a_structured_source_is_not_read_as_an_excluded_name(self):
        """str({'name': 'Reuters'}) contains 'reuters', which must not match."""
        self.assertFalse(intro.is_excluded_source({"name": "Reuters"}))


class IntroductionDuplicateStories(unittest.TestCase):
    """Paging made it possible for one story to arrive twice."""

    def setUp(self):
        self._get = harness.REQUESTS.get
        self._key = intro.SEARCH_API_KEY
        intro.SEARCH_API_KEY = "test-key"

    def tearDown(self):
        harness.REQUESTS.get = self._get
        intro.SEARCH_API_KEY = self._key

    def test_two_redirectors_for_one_story_yield_one_article(self):
        story = "https://pub.example/same-story"
        resolves = {
            "https://www.google.com/goto?url=A": story,
            "https://www.google.com/goto?url=B": story,
            "https://www.google.com/goto?url=C": "https://pub.example/other",
        }
        harness.REQUESTS.get = ResolvingSearchStub(resolves)

        articles = intro.get_news_articles()

        links = [a["link"] for a in articles]
        self.assertEqual(len(links), len(set(links)), links)
        self.assertEqual(links.count(story), 1)


class IntroductionFetchStaysOneWave(unittest.TestCase):
    """A page is consumed whole, so the loop can overshoot the target."""

    def setUp(self):
        self._get = harness.REQUESTS.get
        self._key = intro.SEARCH_API_KEY
        intro.SEARCH_API_KEY = "test-key"

    def tearDown(self):
        harness.REQUESTS.get = self._get
        intro.SEARCH_API_KEY = self._key

    def test_candidates_never_exceed_one_wave_of_workers(self):
        """Nineteen candidates would be two waves, and the budget assumes one."""
        resolves = {f"https://www.google.com/goto?url=R{i}": f"https://pub{i}.example/a"
                    for i in range(30)}
        # Nine of every ten survive, so page 1 ends one short of the target.
        sources = {link: ("" if i % 10 != 9 else "Reuters")
                   for i, link in enumerate(resolves)}
        stub = ResolvingSearchStub(resolves, sources=sources)
        harness.REQUESTS.get = stub

        intro.get_news_articles()

        self.assertGreater(len(stub.pages), 1, "page 1 must fall short of the target")
        self.assertLessEqual(len(stub.fetched), intro.SEARCH_FETCH_WORKERS)


class SearchFailureMustNotPublish(unittest.TestCase):
    """Stated requirement: if the news search fails, no issue goes out.

    Both reviews of the 8 Sep incident recommended the opposite, a degraded
    issue with a fallback introduction. The decision is deliberate and this
    class is the guard on it. Every link in the chain is asserted, because
    the failure only holds if all of them do.
    """

    def setUp(self):
        self._get = harness.REQUESTS.get
        self._key = intro.SEARCH_API_KEY
        intro.SEARCH_API_KEY = "test-key"

    def tearDown(self):
        harness.REQUESTS.get = self._get
        intro.SEARCH_API_KEY = self._key

    def _search_returns(self, status):
        def fail(url, **kwargs):
            if "searchapi.io" in url:
                raise harness.REQUESTS.exceptions.RequestException(f"{status} Server Error")
            raise AssertionError("no article may be fetched without search results")
        harness.REQUESTS.get = fail

    def test_a_503_search_yields_no_articles(self):
        self._search_returns(503)
        self.assertEqual(intro.get_news_articles(), [])

    def test_no_articles_raises_rather_than_writing_a_fallback(self):
        self._search_returns(503)
        cutoff = datetime(2026, 9, 2, 3, 0, tzinfo=timezone.utc)
        with self.assertRaises(Exception) as caught:
            intro.generate_introduction(cutoff)
        self.assertIn("Failed to fetch news articles", str(caught.exception))

    def test_the_model_is_never_called_without_articles(self):
        """A fallback introduction must not be invented from nothing."""
        self._search_returns(503)
        calls = []
        original = intro.send_to_bedrock
        intro.send_to_bedrock = lambda *a, **k: calls.append(a) or "invented"
        try:
            with self.assertRaises(Exception):
                intro.generate_introduction(
                    datetime(2026, 9, 2, 3, 0, tzinfo=timezone.utc)
                )
        finally:
            intro.send_to_bedrock = original
        self.assertEqual(calls, [])

    def test_assembly_refuses_without_the_introduction(self):
        def get_object(Bucket, Key):
            if Key.startswith("introduction"):
                raise ClientError(
                    {"Error": {"Code": "NoSuchKey", "Message": "missing"}}, "GetObject"
                )
            return {"Body": io.BytesIO(b"SECTION"), "LastModified": _now()}

        assemble._s3.responses["get_object"] = get_object
        with self.assertRaises(Exception) as caught:
            assemble.assemble_newsletter("bucket", "2026-09-02")
        self.assertIn("introduction", str(caught.exception))

    def test_an_earlier_runs_introduction_is_not_reused(self):
        """The hole this closes: a broken search plus a leftover file."""
        # A fixed age, not one derived from MAX_SECTION_AGE: a test that
        # computes its input from the constant it checks can only agree with it.
        old = datetime.now(timezone.utc) - timedelta(days=2)

        def get_object(Bucket, Key):
            when = old if Key.startswith("introduction") else _now()
            return {"Body": io.BytesIO(b"SECTION"), "LastModified": when}

        assemble._s3.responses["get_object"] = get_object
        with self.assertRaises(Exception) as caught:
            assemble.assemble_newsletter("bucket", "2026-09-02")
        self.assertIn("earlier run", str(caught.exception))

    def test_an_unknown_write_time_fails_closed(self):
        assemble._s3.responses["get_object"] = lambda **kw: {
            "Body": io.BytesIO(b"SECTION")
        }
        with self.assertRaises(Exception):
            assemble.assemble_newsletter("bucket", "2026-09-02")

    def test_a_section_written_during_this_run_is_accepted(self):
        """The guard must not refuse a healthy run."""
        assemble._s3.responses["get_object"] = lambda **kw: {
            "Body": io.BytesIO(b"SECTION"), "LastModified": _now()
        }
        self.assertIn("SECTION", assemble.assemble_newsletter("bucket", "2026-09-02"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
