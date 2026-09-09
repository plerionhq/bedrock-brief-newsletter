"""
Contracts between components, and behaviours the unit tests stepped over.

An adversarial review of the first cut showed most tests pinned the line that
was edited rather than the behaviour around it. These cover the seams: what a
handler returns, what a template asks for, what one Lambda writes and another
reads, and whether work that must run concurrently actually does.
"""

import io
import json
import re
import sys
import time
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import harness  # noqa: E402


def _now():
    """S3 returns an aware datetime; sections are written during the run."""
    return datetime.now(timezone.utc)

ROOT = Path(__file__).resolve().parent.parent
MARKER = "BEDROCK_BRIEF_SECTION_FAILURE"

intro = harness.load("generate_introduction")
quarry = harness.load("generate_the_quarry")
fresh_cut = harness.load("generate_fresh_cut")
assemble = harness.load("assemble_newsletter")


class Context:
    def __init__(self, seconds=300):
        self.seconds = seconds

    def get_remaining_time_in_millis(self):
        return self.seconds * 1000


def agent_event(**params):
    return {
        "actionGroup": "ag",
        "function": "fn",
        "parameters": [{"name": k, "value": v} for k, v in params.items()],
        "sessionAttributes": {},
        "promptSessionAttributes": {},
    }


class HandlerFailureIsVisible(unittest.TestCase):
    """Handlers cannot raise, so the marker is the only failure signal.

    Without this, assemble_newsletter() could raise correctly while the handler
    one frame up turned it into a silent success.
    """

    def test_assemble_handler_reports_failure_and_stays_well_formed(self):
        def missing(**kwargs):
            raise RuntimeError("no such key")

        assemble._s3.responses["get_object"] = missing
        out = io.StringIO()
        with redirect_stdout(out):
            response = assemble.handler(
                agent_event(date="2026-09-09"), Context()
            )

        self.assertIn(MARKER, out.getvalue())
        self.assertIn("messageVersion", response)
        body = response["response"]["functionResponse"]["responseBody"]["TEXT"]["body"]
        self.assertIn("Error", body)

    def test_introduction_handler_reports_failure_and_stays_well_formed(self):
        original = intro.generate_introduction
        intro.generate_introduction = lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("no articles")
        )
        out = io.StringIO()
        try:
            with redirect_stdout(out):
                response = intro.handler(
                    agent_event(cutoff_date="2026-09-02 03:00:00"), Context()
                )
        finally:
            intro.generate_introduction = original

        self.assertIn(MARKER, out.getvalue())
        self.assertIn("messageVersion", response)

    def test_every_section_handler_has_a_marker_in_its_error_path(self):
        for name in ("generate_introduction", "generate_fresh_cut", "generate_the_quarry",
                     "generate_core_sample", "assemble_newsletter", "publish_ghost_post"):
            text = (ROOT / "lambda" / name / "index.py").read_text()
            with self.subTest(handler=name):
                self.assertIn(MARKER, text)


class TemplateContract(unittest.TestCase):
    """'[Read blog →]()' shipped because the template read a key nobody set."""

    def _template_fields(self, template, object_name):
        text = (ROOT / "templates" / template).read_text()
        # "blog." must not also match the tail of "featured_blog."
        return set(re.findall(rf"(?<![\w]){object_name}\.(\w+)", text))

    def test_quarry_template_fields_are_all_produced(self):
        posts = [{
            "title": "T", "link": "https://aws.example/p", "author": "a",
            "description": "d", "published_date": datetime(2026, 9, 1, tzinfo=timezone.utc),
        }]
        original_analyze = quarry.analyze_posts_with_bedrock
        original_summary = quarry.generate_blog_summary
        quarry.analyze_posts_with_bedrock = lambda p: posts[0]
        quarry.generate_blog_summary = lambda p: "summary"
        try:
            featured = quarry.get_featured_blog(posts)
        finally:
            quarry.analyze_posts_with_bedrock = original_analyze
            quarry.generate_blog_summary = original_summary

        wanted = self._template_fields("the_quarry.md", "featured_blog")
        missing = sorted(wanted - set(featured))
        self.assertEqual(missing, [], f"template reads {missing}, nothing sets them")

    def test_quarry_template_other_blog_fields_are_all_produced(self):
        posts = [{
            "title": f"T{i}", "link": f"https://aws.example/{i}", "author": "a",
            "description": "d", "published_date": datetime(2026, 9, 1, tzinfo=timezone.utc),
        } for i in range(3)]
        original_analyze = quarry.analyze_posts_with_bedrock
        original_summary = quarry.generate_blog_summary
        original_fetch = quarry.fetch_aws_ml_blog_posts
        quarry.analyze_posts_with_bedrock = lambda p: posts[0]
        quarry.generate_blog_summary = lambda p: "summary"
        quarry.fetch_aws_ml_blog_posts = lambda c: posts
        try:
            content = quarry.get_the_quarry_content(datetime.now(timezone.utc))
        finally:
            quarry.analyze_posts_with_bedrock = original_analyze
            quarry.generate_blog_summary = original_summary
            quarry.fetch_aws_ml_blog_posts = original_fetch

        wanted = self._template_fields("the_quarry.md", "blog")
        for entry in content["other_blogs"]:
            self.assertEqual(sorted(wanted - set(entry)), [])


class S3KeyContract(unittest.TestCase):
    """The producer and the consumer must agree on the object name."""

    def test_introduction_writes_the_key_assemble_reads(self):
        import os
        os.environ["CONTENT_BUCKET_NAME"] = "bucket"
        original = intro.generate_introduction
        intro.generate_introduction = lambda *a, **k: "INTRO BODY"
        intro._s3.calls.clear()
        try:
            intro.handler(
                agent_event(cutoff_date="2026-09-02 03:00:00"),
                Context(seconds=10),  # too little for the image stage
            )
        finally:
            intro.generate_introduction = original

        written = [kw["Key"] for name, kw in intro._s3.calls if name == "put_object"]
        self.assertTrue(written, "introduction was never saved")

        served = {}

        def get_object(Bucket, Key):
            served[Key] = True
            if Key not in {written[0], "fresh_cut_2026-09-02.md",
                           "the_quarry_2026-09-02.md", "core_sample_2026-09-02.md"}:
                raise RuntimeError(f"unexpected key {Key}")
            return {"Body": io.BytesIO(b"SECTION"), "LastModified": _now()}

        assemble._s3.responses["get_object"] = get_object
        assemble.assemble_newsletter("bucket", "2026-09-02")
        self.assertIn(written[0], served,
                      "assemble never asked for the key the introduction wrote")


class AssembleRequiresEverySection(unittest.TestCase):
    """Not just the introduction: any missing section must stop the issue."""

    def _run_missing(self, absent):
        present = {
            f"{s}_2026-09-09.md": s.upper()
            for s in ("introduction", "fresh_cut", "the_quarry", "core_sample")
            if s != absent
        }

        def get_object(Bucket, Key):
            if Key not in present:
                raise RuntimeError("missing")
            return {"Body": io.BytesIO(present[Key].encode()), "LastModified": _now()}

        assemble._s3.responses["get_object"] = get_object
        return assemble.assemble_newsletter("bucket", "2026-09-09")

    def test_each_section_is_individually_required(self):
        for section in ("introduction", "fresh_cut", "the_quarry", "core_sample"):
            with self.subTest(missing=section):
                with self.assertRaises(Exception) as ctx:
                    self._run_missing(section)
                self.assertIn(section, str(ctx.exception))


class WorkThatMustBeConcurrentIsConcurrent(unittest.TestCase):
    """The outage fix was parallelism. Counting calls cannot observe it."""

    DELAY = 0.15
    CANDIDATES = 8

    def test_article_fetches_overlap(self):
        links = [f"https://h{i}.example/a" for i in range(self.CANDIDATES)]

        def slow(url, **kwargs):
            if "searchapi.io" in url:
                return _Resp(url, payload={"organic_results": [
                    {"link": u, "title": "t"} for u in links]})
            time.sleep(self.DELAY)
            return _Resp(url)

        original_get, original_key = harness.REQUESTS.get, intro.SEARCH_API_KEY
        harness.REQUESTS.get = slow
        intro.SEARCH_API_KEY = "k"
        try:
            start = time.monotonic()
            intro.get_news_articles()
            elapsed = time.monotonic() - start
        finally:
            harness.REQUESTS.get = original_get
            intro.SEARCH_API_KEY = original_key

        serial = self.DELAY * self.CANDIDATES
        self.assertLess(elapsed, serial / 2,
                        f"fetches look serial: {elapsed:.2f}s vs {serial:.2f}s serial")

    def test_fresh_cut_summaries_overlap(self):
        # Deliberately unrelated titles: near-identical ones would be
        # collapsed by the dedupe and there would be nothing to parallelise.
        subjects = [
            "Amazon Bedrock adds web search grounding",
            "Amazon Connect launches automated evaluations for Malay",
            "AWS Config supports sixty new resource types",
            "Amazon Quick syncs MCP server tool settings",
            "AWS Lambda SnapStart now supports container images",
            "Amazon SageMaker introduces notebook CI/CD manifests",
            "Amazon Textract improves handwriting extraction accuracy",
            "Amazon Polly ships a new long form voice",
            "AWS Agent Registry manages tools at scale",
            "Amazon Transcribe expands medical vocabulary coverage",
        ]
        entries = [
            type("E", (), {
                "title": subject,
                "description": "An Amazon Bedrock AI announcement.",
                "link": f"https://aws.example/{i}",
                "published_parsed": (2026, 9, 3, 12, 0, 0, 0, 0, 0),
            })()
            for i, subject in enumerate(subjects)
        ]

        def slow_summary(title, description):
            time.sleep(self.DELAY)
            return "summary"

        originals = (harness.REQUESTS.get, fresh_cut.feedparser.parse,
                     fresh_cut.generate_announcement_summary)
        harness.REQUESTS.get = lambda *a, **k: _Resp("rss", text="")
        fresh_cut.feedparser.parse = lambda content: type("F", (), {"entries": entries})()
        fresh_cut.generate_announcement_summary = slow_summary
        try:
            start = time.monotonic()
            got = fresh_cut.fetch_aws_announcements(datetime(2026, 9, 1, tzinfo=timezone.utc))
            elapsed = time.monotonic() - start
        finally:
            (harness.REQUESTS.get, fresh_cut.feedparser.parse,
             fresh_cut.generate_announcement_summary) = originals

        self.assertGreater(len(got), 1)
        serial = self.DELAY * len(got)
        self.assertLess(elapsed, serial / 2,
                        f"summaries look serial: {elapsed:.2f}s vs {serial:.2f}s serial")


class CharsetRecovery(unittest.TestCase):
    """A server sending text/html with no charset made requests guess latin-1."""

    def test_meta_charset_is_recovered_rather_than_mojibake(self):
        body_utf8 = "<html><meta charset='utf-8'>Don’t</html>".encode("utf-8")

        class Resp:
            url = "https://h.example/a"
            status_code = 200
            encoding = "ISO-8859-1"          # what requests assumes with no charset
            headers = {"content-type": "text/html"}
            content = body_utf8

            @property
            def text(self):
                return self.content.decode(self.encoding)

            def raise_for_status(self):
                pass

        original_get = harness.REQUESTS.get
        original_enc = harness.REQUESTS.utils.get_encodings_from_content
        harness.REQUESTS.get = lambda url, **kw: Resp()
        harness.REQUESTS.utils.get_encodings_from_content = lambda c: ["utf-8"]
        try:
            page = intro.fetch_article_html("https://h.example/a")
        finally:
            harness.REQUESTS.get = original_get
            harness.REQUESTS.utils.get_encodings_from_content = original_enc

        self.assertIsNotNone(page)
        self.assertIn("’", page["html"])
        self.assertNotIn("â", page["html"])  # the mojibake form


class RedirectsAreActuallyFollowed(unittest.TestCase):
    """Resolution must come from following redirects, not from the caller."""

    def test_link_resolution_requires_allow_redirects(self):
        captured = {}

        def capture(url, **kwargs):
            captured.update(kwargs)
            resp = _Resp(url)
            # Only a caller that opted into redirects gets the resolved URL.
            resp.url = ("https://real.example/story"
                        if kwargs.get("allow_redirects") else url)
            return resp

        original = harness.REQUESTS.get
        harness.REQUESTS.get = capture
        try:
            page = intro.fetch_article_html("https://www.google.com/goto?url=OPAQUE")
        finally:
            harness.REQUESTS.get = original

        self.assertTrue(captured.get("allow_redirects"),
                        "must opt into redirects to resolve the real article URL")
        self.assertEqual(page["url"], "https://real.example/story")

    def test_redirect_chain_is_capped(self):
        self.assertLessEqual(intro.MAX_REDIRECTS, 10)
        self.assertGreaterEqual(intro.MAX_REDIRECTS, 1)


class LiteralLimits(unittest.TestCase):
    """Assert the intended numbers, not whatever the constant happens to say."""

    def test_articles_and_candidates(self):
        self.assertEqual(intro.MAX_ARTICLES, 5)
        self.assertEqual(intro.CANDIDATE_TARGET, 10)
        # The fetch must stay inside one wave, or the budget table is wrong.
        self.assertLessEqual(intro.CANDIDATE_TARGET, intro.SEARCH_FETCH_WORKERS)

    def test_a_section_belongs_to_the_run_that_wrote_it(self):
        """The window a stale section is judged against. Assert the number."""
        self.assertEqual(assemble.MAX_SECTION_AGE, timedelta(hours=12))

    def test_other_blogs_cap_matches_the_video_cap(self):
        self.assertEqual(quarry.MAX_OTHER_BLOGS, 5)

    def test_fresh_cut_announcement_cap(self):
        self.assertEqual(fresh_cut.MAX_ANNOUNCEMENTS, 10)

    def test_dedupe_threshold_is_in_a_sane_band(self):
        self.assertGreater(fresh_cut.TITLE_SIMILARITY_LIMIT, 0.6)
        self.assertLess(fresh_cut.TITLE_SIMILARITY_LIMIT, 0.9)


class _Resp:
    def __init__(self, url, text="<html></html>", status=200, payload=None):
        self.url = url
        self.text = text
        self.content = text.encode()
        self.encoding = "utf-8"
        self.headers = {"content-type": "text/html; charset=utf-8"}
        self.status_code = status
        self._payload = payload

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise harness.REQUESTS.exceptions.RequestException(str(self.status_code))




class PublishLevelImageOptionality(unittest.TestCase):
    """Testing upload_feature_image alone left the caller one frame up untested."""

    def test_whole_publish_survives_a_missing_image(self):
        publish = harness.load("publish_ghost_post")
        publish.GHOST_URL = "https://ghost.example"
        publish.GHOST_API_KEY = "kid:deadbeef"
        import os
        os.environ["CONTENT_BUCKET_NAME"] = "bucket"

        def get_object(Bucket, Key):
            if Key.endswith("_feature.png"):
                raise RuntimeError("no image this week")
            return {"Body": io.BytesIO(b"# newsletter body")}

        publish._s3.responses["get_object"] = get_object
        captured = {}

        def post(url, **kwargs):
            captured["created"] = True
            return _Resp(url, status=201, payload={"posts": [
                {"id": "p1", "updated_at": "t", "title": "x", "url": "u"}]})

        def put(url, **kwargs):
            return _Resp(url, status=200, payload={"posts": [
                {"id": "p1", "updated_at": "t", "title": "x", "url": "u"}]})

        originals = (harness.REQUESTS.post, harness.REQUESTS.put)
        harness.REQUESTS.post, harness.REQUESTS.put = post, put
        try:
            result = publish.publish_newsletter_to_ghost("Title", datetime(2026, 9, 9, tzinfo=timezone.utc))
        finally:
            harness.REQUESTS.post, harness.REQUESTS.put = originals

        self.assertTrue(captured.get("created"), "no image must not stop the post")
        self.assertIsNotNone(result)


class ScheduledTitleMatchesPublishDate(unittest.TestCase):
    """An off-cadence run once titled an issue with the content cutoff date."""

    def test_title_is_overridden_with_the_scheduled_date(self):
        publish = harness.load("publish_ghost_post")
        publish.GHOST_URL = "https://ghost.example"
        publish.GHOST_API_KEY = "kid:deadbeef"
        seen = {}

        def post(url, **kwargs):
            return _Resp(url, status=201, payload={"posts": [
                {"id": "p1", "updated_at": "t", "title": "AGENT TITLE", "url": "u"}]})

        def put(url, **kwargs):
            seen.update(kwargs.get("json", {}).get("posts", [{}])[0])
            return _Resp(url, status=200, payload={"posts": [
                {"id": "p1", "updated_at": "t", "title": "x", "url": "u"}]})

        originals = (harness.REQUESTS.post, harness.REQUESTS.put)
        harness.REQUESTS.post, harness.REQUESTS.put = post, put
        try:
            publish.create_and_schedule_post(
                "Bedrock Brief 16 Jul 2026", "body",
                "https://ghost.example", "kid:deadbeef",
            )
        finally:
            harness.REQUESTS.post, harness.REQUESTS.put = originals

        self.assertIn("title", seen)
        self.assertNotEqual(seen["title"], "Bedrock Brief 16 Jul 2026",
                            "title must be rebuilt from the scheduled publish date")
        self.assertRegex(seen["title"], r"^Bedrock Brief \d{2} \w{3} \d{4}$")
        # And it must match the date it is actually scheduled for.
        published_at = seen["published_at"][:10]
        self.assertIn(published_at[:4], seen["title"])


class OrchestratorSurfacesFailure(unittest.TestCase):
    """make_scheduled_issue is the one Lambda whose Errors metric can fire."""

    def test_handler_raises_when_the_agent_returns_nothing(self):
        orch = harness.load("make_scheduled_issue")
        orch.prepare_agent = lambda client, agent_id: True
        orch.invoke_agent = lambda *a, **k: None
        with self.assertRaises(Exception):
            orch.handler({}, Context())

    def test_handler_raises_when_preparation_fails(self):
        orch = harness.load("make_scheduled_issue")
        orch.prepare_agent = lambda client, agent_id: False
        with self.assertRaises(Exception):
            orch.handler({}, Context())


class AgentClient:
    """Stands in for bedrock-agent-runtime, returning a built event stream."""

    def __init__(self, events):
        self.events = events

    def invoke_agent(self, **kwargs):
        return {"completion": self.events}


def agent_events(actions, answer="<answer>done</answer>"):
    """The trace stream the runtime emits: an input names the output after it."""
    events = []
    for name, text in actions:
        events.append({"trace": {"trace": {"orchestrationTrace": {
            "invocationInput": {
                "actionGroupInvocationInput": {"actionGroupName": name}
            }}}}})
        events.append({"trace": {"trace": {"orchestrationTrace": {
            "observation": {"actionGroupInvocationOutput": {"text": text}}
        }}}})
    events.append({"chunk": {"bytes": answer.encode()}})
    return events


class OrchestratorRequiresPublication(unittest.TestCase):
    """2026-09-09: nothing was published and the run still reported success.

    The agent returns a well-formed final answer when a section fails, so a
    final answer cannot be the success signal.
    """

    # The shape publish_ghost_post actually returns on success.
    SUCCESS = json.dumps({
        "id": "6aa0f99733ea7b000133c7c0",
        "title": "Bedrock Brief 09 Sep 2026",
        "url": "https://bedrockbrief.com/p/abc/",
        "status": "scheduled",
        "scheduled_at": "2026-09-09T13:00:00Z",
        "email_configured": True,
    })

    def _run(self, actions):
        orch = harness.load("make_scheduled_issue")
        client = AgentClient(agent_events(actions))
        return orch, orch.invoke_agent(client, "A", "B", "prompt", "session")

    def test_publishing_is_recorded_as_published(self):
        _, result = self._run([
            ("GenerateIntroductionActionGroup", "Introduction saved to S3"),
            ("PublishGhostPostActionGroup", self.SUCCESS),
        ])
        self.assertTrue(result["published"])
        self.assertEqual(result["failures"], [])

    def test_a_created_but_unscheduled_draft_is_not_published(self):
        """The worst case: a draft in Ghost looks identical to a shipped issue."""
        _, result = self._run([("PublishGhostPostActionGroup", json.dumps({
            "status": "draft",
            "error": "Failed to schedule post",
            "scheduled_at": None,
        }))])
        self.assertFalse(result["published"])
        self.assertTrue(result["failures"])

    def test_a_null_result_is_not_published(self):
        """publish returns None when post creation fails; json.dumps makes it 'null'."""
        _, result = self._run([("PublishGhostPostActionGroup", "null")])
        self.assertFalse(result["published"])
        self.assertTrue(result["failures"])

    def test_runtime_authored_failure_text_is_not_published(self):
        """When the Lambda errors or throttles, Bedrock writes this, not us."""
        for text in ("DependencyFailedException: the Lambda function failed",
                     "The action group invocation failed with an internal error"):
            with self.subTest(text=text):
                _, result = self._run([("PublishGhostPostActionGroup", text)])
                self.assertFalse(result["published"])
                self.assertTrue(result["failures"])

    def test_outputs_are_joined_to_inputs_by_trace_id(self):
        """Two inputs before an observation must not misattribute the outcome."""
        orch = harness.load("make_scheduled_issue")
        events = [
            {"trace": {"trace": {"orchestrationTrace": {
                "traceId": "t1",
                "invocationInput": {"traceId": "t1", "actionGroupInvocationInput": {
                    "actionGroupName": "GenerateIntroductionActionGroup"}}}}}},
            {"trace": {"trace": {"orchestrationTrace": {
                "traceId": "t2",
                "invocationInput": {"traceId": "t2", "actionGroupInvocationInput": {
                    "actionGroupName": "PublishGhostPostActionGroup"}}}}}},
            # The introduction's outcome arrives last, after the publish input.
            {"trace": {"trace": {"orchestrationTrace": {
                "observation": {"traceId": "t1", "actionGroupInvocationOutput": {
                    "text": "Error occurred while generating introduction: boom"}}}}}},
            {"chunk": {"bytes": b"done"}},
        ]
        result = orch.invoke_agent(AgentClient(events), "A", "B", "p", "s")

        self.assertFalse(result["published"], "publish never reported anything")
        self.assertIn("GenerateIntroductionActionGroup", result["failures"][0])

    def test_an_orphan_observation_does_not_crash_the_run(self):
        orch = harness.load("make_scheduled_issue")
        events = [
            {"trace": {"trace": {"orchestrationTrace": {
                "observation": {"traceId": "nope", "actionGroupInvocationOutput": {
                    "text": "Error occurred while publishing Ghost post: boom"}}}}}},
            {"chunk": {"bytes": b"done"}},
        ]
        result = orch.invoke_agent(AgentClient(events), "A", "B", "p", "s")
        self.assertFalse(result["published"])
        self.assertTrue(result["failures"])

    def test_the_publish_action_group_name_matches_the_agent_config(self):
        """A rename in CDK would otherwise fail every run, blaming the agent."""
        orch = harness.load("make_scheduled_issue")
        config = (Path(__file__).resolve().parent.parent
                  / "bedrock" / "agent_config.py").read_text()
        self.assertIn(f'action_group_name="{orch.PUBLISH_ACTION_GROUP}"', config)

    def test_the_real_9_sep_run_is_not_a_success(self):
        _, result = self._run([
            ("GenerateIntroductionActionGroup",
             "Error occurred while generating introduction: Failed to fetch "
             "news articles for introduction generation"),
            ("AssembleNewsletterActionGroup",
             "Error occurred while assembling newsletter: Cannot assemble "
             "newsletter for 2026-09-02: missing sections: introduction"),
        ])
        self.assertFalse(result["published"])
        self.assertEqual(len(result["failures"]), 2)

    def test_a_failing_publish_does_not_count_as_published(self):
        _, result = self._run([
            ("PublishGhostPostActionGroup",
             "Error occurred while publishing Ghost post: 500 from Ghost"),
        ])
        self.assertFalse(result["published"])
        self.assertTrue(result["failures"])

    def test_handler_raises_when_the_agent_answered_but_published_nothing(self):
        orch = harness.load("make_scheduled_issue")
        orch.prepare_agent = lambda client, agent_id: True
        orch.invoke_agent = lambda *a, **k: {
            "completion": "I could not complete the assembly and publication.",
            "published": False,
            "failures": ["GenerateIntroductionActionGroup: Error occurred ..."],
        }
        with self.assertRaises(Exception) as caught:
            orch.handler({}, Context())
        self.assertIn("without publishing", str(caught.exception))

    def test_handler_returns_success_once_publishing_actually_ran(self):
        orch = harness.load("make_scheduled_issue")
        orch.prepare_agent = lambda client, agent_id: True
        orch.invoke_agent = lambda *a, **k: {
            "completion": "done", "published": True, "failures": [],
        }
        response = orch.handler({}, Context())
        self.assertEqual(response["statusCode"], 200)


if __name__ == "__main__":
    unittest.main(verbosity=2)
