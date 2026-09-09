"""
Every Lambda must finish inside its own CloudFormation timeout.

The outages came from calls whose worst case outran the Lambda that made them.
The trap when testing that is to compute the expected budget the same way the
code does, so both can be wrong together. Instead the worst case is written out
by hand below, per call site, and the test checks two separate things:

  1. the hand-written table matches the bounds actually configured in the code
  2. the stack timeout is at least the hand-written total

A mutation that changes a constant breaks (1). A mutation that shrinks a Lambda
timeout breaks (2). Changing both to agree still breaks, because the literals
here are not derived from either.
"""

import re
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import harness  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
STACK = (ROOT / "stacks" / "bedrock_brief_stack.py").read_text()


def source(handler):
    return (ROOT / "lambda" / handler / "index.py").read_text()


def stack_timeout(construct_id):
    block = re.search(
        rf'_lambda\.Function\(\s*\n\s*self,\s*"{construct_id}"(.*?)\n        \)',
        STACK, re.DOTALL,
    )
    assert block, f"no Function block for {construct_id}"
    seconds = re.search(r"timeout=cdk\.Duration\.seconds\((\d+)\)", block.group(1))
    assert seconds, f"no timeout for {construct_id}"
    return int(seconds.group(1))


# handler -> (construct id, [(label, call sites, seconds each)], hand-added total)
# Sequential calls add up. Calls inside a ThreadPoolExecutor count once.
BUDGETS = {
    "generate_introduction": ("GenerateIntroductionFunction", [
        ("search api, up to 4 pages", 4, 30),
        ("article fetch, one wave, 1 + 5 redirect hops at 10s", 1, 60),
        ("introduction model call", 1, 90),
        ("save introduction to s3", 1, 20),
    ], 290),
    "generate_fresh_cut": ("GenerateFreshCutFunction", [
        ("rss", 1, 15),
        ("summaries, parallel", 1, 60),
        ("save to s3", 1, 20),
    ], 95),
    "generate_the_quarry": ("GenerateTheQuarryFunction", [
        ("rss", 1, 15),
        ("model calls: pick featured, then summarise", 2, 60),
        ("save to s3", 1, 20),
    ], 155),
    "generate_core_sample": ("GenerateCoreSampleFunction", [
        ("youtube: 3 channels x 3 calls", 9, 15),
        ("transcript, socket bounded", 1, 20),
        ("model calls: pick featured, then summarise", 2, 60),
        ("save to s3", 1, 20),
    ], 295),
    "assemble_newsletter": ("AssembleNewsletterFunction", [
        ("read four sections", 4, 20),
        ("save newsletter", 1, 20),
    ], 100),
    "publish_ghost_post": ("PublishGhostPostFunction", [
        ("read newsletter and image from s3", 2, 20),
        ("ghost: create, upload image, set image, schedule", 4, 15),
    ], 100),
}


class HandWrittenBudgetsAreInternallyConsistent(unittest.TestCase):
    def test_line_items_sum_to_the_stated_total(self):
        for handler, (_, items, total) in BUDGETS.items():
            with self.subTest(handler=handler):
                self.assertEqual(
                    sum(n * secs for _, n, secs in items), total,
                    "the table does not add up; fix the arithmetic, not the total",
                )


class StackTimeoutsCoverTheWorstCase(unittest.TestCase):
    def test_each_lambda_can_finish(self):
        for handler, (construct_id, items, total) in BUDGETS.items():
            with self.subTest(handler=handler):
                budget = stack_timeout(construct_id)
                detail = "; ".join(f"{label} {n}x{secs}s" for label, n, secs in items)
                self.assertGreaterEqual(
                    budget, total,
                    f"{handler}: worst case {total}s ({detail}) "
                    f"exceeds its {budget}s Lambda timeout",
                )


class ConfiguredBoundsMatchTheTable(unittest.TestCase):
    """If a constant moves, the table above must move with it."""

    def test_introduction_constants(self):
        intro = harness.load("generate_introduction")
        self.assertEqual(intro.SEARCH_TIMEOUT_SECONDS, 30)
        self.assertEqual(intro.SEARCH_PAGES_MAX, 4)
        self.assertEqual(intro.ARTICLE_TIMEOUT_SECONDS, 10)
        self.assertEqual(intro.MAX_REDIRECTS, 5)
        cfg = intro._bedrock.kwargs["config"]
        self.assertEqual(cfg.read_timeout, 45)
        self.assertEqual(cfg.retries["total_max_attempts"], 2)  # 90s
        s3 = intro._s3.kwargs["config"]
        self.assertEqual(s3.read_timeout, 10)
        self.assertEqual(s3.retries["total_max_attempts"], 2)   # 20s

    def test_section_model_and_s3_bounds(self):
        for name in ("generate_fresh_cut", "generate_the_quarry", "generate_core_sample"):
            module = harness.load(name)
            with self.subTest(handler=name):
                cfg = module._bedrock.kwargs["config"]
                self.assertEqual(cfg.read_timeout, 30)
                self.assertEqual(cfg.retries["total_max_attempts"], 2)  # 60s
                s3 = module._s3.kwargs["config"]
                self.assertEqual(s3.read_timeout, 10)
                self.assertEqual(s3.retries["total_max_attempts"], 2)   # 20s
                # fresh cut names its feed bound RSS_TIMEOUT_SECONDS.
                http_bound = getattr(
                    module, "HTTP_TIMEOUT_SECONDS",
                    getattr(module, "RSS_TIMEOUT_SECONDS", None),
                )
                self.assertEqual(http_bound, 15)

    def test_publish_bounds(self):
        publish = harness.load("publish_ghost_post")
        self.assertEqual(publish.GHOST_TIMEOUT_SECONDS, 15)
        s3 = publish._s3.kwargs["config"]
        self.assertEqual(s3.read_timeout, 10)
        self.assertEqual(s3.retries["total_max_attempts"], 2)

    def test_image_stage_budget_covers_prompt_call_plus_one_attempt(self):
        intro = harness.load("generate_introduction")
        # 90s prompt call (45 x 2) + one attempt. Written out, not derived.
        self.assertEqual(intro.IMAGE_MODEL_READ_TIMEOUT, 45)
        self.assertGreaterEqual(intro.IMAGE_ATTEMPT_SECONDS, 45 + 20)
        self.assertGreaterEqual(
            intro.IMAGE_STAGE_BUDGET_SECONDS, 90 + intro.IMAGE_ATTEMPT_SECONDS
        )

    def test_image_attempt_budget_is_not_the_model_timeout(self):
        """They were the same number, which made the guard unfalsifiable."""
        intro = harness.load("generate_introduction")
        self.assertNotEqual(intro.IMAGE_ATTEMPT_SECONDS, intro.IMAGE_MODEL_READ_TIMEOUT)

    def test_introduction_finishes_whether_or_not_the_image_runs(self):
        """Two separate cases, because the guard makes them independent.

        Skip case: the head alone must fit. Enter case: the stage is only
        entered with IMAGE_STAGE_BUDGET_SECONDS remaining, so the total cannot
        exceed the Lambda timeout provided that budget covers the real cost.
        """
        budget = stack_timeout("GenerateIntroductionFunction")
        head = BUDGETS["generate_introduction"][2]
        intro = harness.load("generate_introduction")
        self.assertGreaterEqual(budget, head, "head alone overruns the Lambda")
        self.assertGreaterEqual(
            intro.IMAGE_STAGE_BUDGET_SECONDS, 90 + intro.IMAGE_ATTEMPT_SECONDS,
            "entering the image stage can overrun the Lambda",
        )


class NoUnboundedCalls(unittest.TestCase):
    HANDLERS = list(BUDGETS) + ["make_scheduled_issue"]

    def test_no_client_uses_the_ambiguous_max_attempts_key(self):
        offenders = []
        for name in self.HANDLERS:
            for line in source(name).splitlines():
                if line.strip().startswith("#"):
                    continue
                if re.search(r'retries=\{[^}]*"max_attempts"', line):
                    offenders.append(f"{name}: {line.strip()}")
        self.assertEqual(offenders, [], "use total_max_attempts, which means what it says")

    def test_every_boto3_client_is_given_a_config(self):
        """Covers clients built inside functions, which module import misses."""
        offenders = []
        for name in self.HANDLERS:
            text = source(name)
            for match in re.finditer(r"boto3\.client\((.*?)\n\s*\)", text, re.DOTALL):
                if "config=" not in match.group(1):
                    offenders.append(f"{name}: {match.group(1)[:60]}")
            for match in re.finditer(r"boto3\.client\([^\n]*\)", text):
                if "config=" not in match.group(0):
                    offenders.append(f"{name}: {match.group(0)[:60]}")
        self.assertEqual(offenders, [], "a default-config client outlives its Lambda")

    def test_no_http_call_omits_a_timeout(self):
        offenders = []
        for name in self.HANDLERS:
            text = source(name)
            for match in re.finditer(
                r"(?:requests|session)\.(get|post|put)\((.*?)\)\n", text, re.DOTALL
            ):
                if "timeout" not in match.group(2):
                    offenders.append(f"{name}: {match.group(1)}")
        self.assertEqual(offenders, [], "every outbound HTTP call needs a timeout")

    def test_redirects_are_capped_where_they_are_followed(self):
        """requests re-applies its timeout on every hop, up to 30 by default."""
        text = source("generate_introduction")
        self.assertIn("max_redirects", text)

    def test_feedparser_never_fetches(self):
        """feedparser.parse(url) fetches with no timeout at all."""
        offenders = []
        for name in self.HANDLERS:
            for line in source(name).splitlines():
                stripped = line.strip()
                if stripped.startswith("#") or "feedparser.parse" not in stripped:
                    continue
                # Parsing already-fetched bytes is the safe form.
                if not re.search(r"feedparser\.parse\(\s*(response\.content|content)\s*\)", stripped):
                    offenders.append(f"{name}: {stripped}")
        self.assertEqual(offenders, [], "fetch with requests, then parse the bytes")

    def test_transcript_api_is_socket_bounded(self):
        """YouTubeTranscriptApi exposes no timeout, so nothing else can bound it."""
        text = source("generate_core_sample")
        self.assertIn("socket.setdefaulttimeout", text)


class FailuresAreVisible(unittest.TestCase):
    """Section handlers cannot raise, so the marker is the only signal."""

    MARKER = "BEDROCK_BRIEF_SECTION_FAILURE"

    def test_every_section_handler_logs_the_marker_on_failure(self):
        missing = [n for n in BUDGETS if self.MARKER not in source(n)]
        self.assertEqual(missing, [], "these failures would be silent")

    def test_stack_alarms_on_the_marker_not_on_lambda_errors(self):
        self.assertIn(self.MARKER, STACK)
        self.assertIn("MetricFilter", STACK)
        self.assertIn("BedrockBrief-Section-Failure", STACK)

    def test_orchestrator_still_raises_so_its_error_metric_works(self):
        text = source("make_scheduled_issue")
        self.assertIn("raise", text)
        self.assertIn("BedrockBrief-ScheduledNewsletter-Failure", STACK)




class GuardBudgetsAreRealNumbers(unittest.TestCase):
    """Guards derived from the value they guard cannot fail. Use literals.

    The Bedrock stage costs a 90s model call (45 x 2) plus a 20s S3 save, so a
    guard below 110 lets the Lambda start work it cannot finish.
    """

    def test_bedrock_stage_budget_covers_the_call_and_the_save(self):
        intro = harness.load("generate_introduction")
        self.assertGreaterEqual(intro.BEDROCK_STAGE_BUDGET_SECONDS, 110)

    def test_orchestrator_client_bounds(self):
        """Built inside the handler, so module import alone never sees them."""
        orch = harness.load("make_scheduled_issue")
        runtime = orch.AGENT_RUNTIME_CONFIG
        self.assertEqual(runtime.read_timeout, 480)
        self.assertEqual(runtime.retries["total_max_attempts"], 1)
        control = orch.AGENT_CONTROL_CONFIG
        self.assertEqual(control.read_timeout, 15)
        self.assertEqual(control.retries["total_max_attempts"], 3)

    def test_orchestrator_worst_case_fits_its_lambda(self):
        orch = harness.load("make_scheduled_issue")
        budget = stack_timeout("MakeScheduledIssueFunction")
        # 300s preparation wait (wall clock bounded) + one 480s streaming gap.
        worst = 300 + (
            orch.AGENT_RUNTIME_CONFIG.read_timeout
            * orch.AGENT_RUNTIME_CONFIG.retries["total_max_attempts"]
        )
        self.assertLessEqual(worst, budget, f"orchestrator worst case {worst}s > {budget}s")

    def test_preparation_wait_is_bounded_by_wall_clock(self):
        """Counting only our own sleeps understated how long the loop runs."""
        self.assertIn("time.monotonic()", source("make_scheduled_issue"))


class ComputeMatchesTheWork(unittest.TestCase):
    def test_introduction_has_a_full_vcpu(self):
        """512MB is ~0.36 vCPU. The article-parse budget assumes one whole one,
        and Lambda bills memory x duration, so this is close to cost-neutral."""
        block = re.search(
            r'_lambda\.Function\(\s*\n\s*self,\s*"GenerateIntroductionFunction"(.*?)\n        \)',
            STACK, re.DOTALL,
        )
        memory = int(re.search(r"memory_size=(\d+)", block.group(1)).group(1))
        self.assertGreaterEqual(memory, 1769)


if __name__ == "__main__":
    unittest.main(verbosity=2)
