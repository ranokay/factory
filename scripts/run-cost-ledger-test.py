#!/usr/bin/env python3
import contextlib
import importlib.util
import io
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
FIXTURES = SCRIPTS / "fixtures" / "run-cost-ledger"
spec = importlib.util.spec_from_file_location("run_cost_ledger", SCRIPTS / "run-cost-ledger.py")
ledger = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ledger)

MODEL = "opencode-go/deepseek-v4.1-flash"


def receipt(cost, fallback="no", attempts=1, model=MODEL, variant="max"):
    return "\n".join([
        "<!-- factory-evidence -->",
        "",
        "## Verification Evidence",
        "",
        "<details>",
        "<summary>Run receipt</summary>",
        "",
        f"- Worker model: `{model}` (variant `{variant}`)",
        f"- Fallback used: {fallback}",
        f"- Attempts: {attempts}",
        f"- Token cost: {cost}",
        "- Gates run:",
        "  - `mise run check` — exit 0",
        "</details>",
    ])


class MemorySource:
    def __init__(self, prs, tags):
        self.prs = prs
        self.tag_list = tags

    def pull_requests(self):
        return [{"repo": pr["repo"], "number": pr["number"]} for pr in self.prs]

    def comments(self, repo, number):
        for pr in self.prs:
            if pr["repo"] == repo and pr["number"] == number:
                return pr["comments"]
        raise AssertionError(f"no PR {repo}#{number}")

    def tags(self):
        return [(name, ledger.parse_time(when)) for name, when in self.tag_list]


def one_run(cost, **kwargs):
    source = MemorySource(
        [{"repo": "ranokay/factory", "number": 1,
          "comments": [{"created_at": "2026-11-23T10:00:00Z", "body": receipt(cost, **kwargs)}]}],
        [("v0.4.0", "2026-11-22T00:00:00Z")],
    )
    rows, _, _ = ledger.collect(source)
    if len(rows) != 1:
        raise AssertionError(f"expected one row, got {len(rows)}")
    return rows[0]


def run_cli(*argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = ledger.main([*argv[:1], "--fixtures", str(FIXTURES), *argv[1:]])
    return code, out.getvalue(), err.getvalue()


class TokenCostTests(unittest.TestCase):
    def test_both_live_formats_parse_through_one_rule(self):
        row = one_run("577,143 input / 22,708 output / 36,511 reasoning; 45,194,496 cache read; $0.00 (OpenCode Go plan)")
        self.assertEqual((row["status"], row["usage"]["input"], row["usage"]["cache_read"]), ("usage", 577143, 45194496))
        self.assertEqual((row["usage"]["output"], row["usage"]["reasoning"], row["usage"]["cache_write"]), (22708, 36511, None))
        row = one_run("451637 input + 1139456 cache-read + 5484 reasoning + 1598 output tokens; dollar cost not reported by opencode-go")
        self.assertEqual((row["status"], row["usage"]["cache_read"], row["usage"]["output"]), ("usage", 1139456, 1598))

    def test_cache_write_is_recognised(self):
        row = one_run("1 input; 2 cache write; 3 output")
        self.assertEqual((row["usage"]["cache_write"], row["usage"]["reasoning"]), (2, None))

    def test_unavailable_is_missing_even_with_numbers_in_reason(self):
        row = one_run("unavailable (the harness reports 0 input tokens)")
        self.assertEqual(row["status"], "missing")
        self.assertTrue(all(value is None for value in row["usage"].values()))

    def test_unavailable_is_missing_in_any_casing(self):
        self.assertEqual(one_run("Unavailable (no usage reported)")["status"], "missing")
        self.assertEqual(one_run("UNAVAILABLE (no usage reported)")["status"], "missing")

    def test_unavailable_without_parentheses_is_malformed(self):
        self.assertEqual(one_run("unavailable")["status"], "malformed")

    def test_text_without_a_usage_pair_is_malformed(self):
        row = one_run("lots of tokens")
        self.assertEqual((row["status"], row["reason"]), ("malformed", "Token cost has no recognised usage pair"))

    def test_repeated_label_is_malformed(self):
        self.assertEqual(one_run("1 input; 2 input")["status"], "malformed")

    def test_receipt_without_cost_line_is_malformed_with_reason(self):
        body = receipt("1 input").replace("- Token cost: 1 input\n", "")
        source = MemorySource(
            [{"repo": "ranokay/factory", "number": 2,
              "comments": [{"created_at": "2026-11-23T10:00:00Z", "body": body}]}],
            [],
        )
        rows, _, _ = ledger.collect(source)
        self.assertEqual((rows[0]["status"], rows[0]["reason"]), ("malformed", "receipt has no cost line"))


class EvidenceCommentTests(unittest.TestCase):
    def test_only_marker_comments_count_and_several_are_malformed(self):
        body = receipt("1 input")
        source = MemorySource(
            [
                {"repo": "ranokay/factory", "number": 3, "comments": [
                    {"created_at": "2026-11-23T10:00:00Z", "body": "unrelated comment"},
                    {"created_at": "2026-11-23T10:00:00Z", "body": body},
                    {"created_at": "2026-11-23T11:00:00Z", "body": body},
                ]},
                {"repo": "ranokay/factory", "number": 4, "comments": [
                    {"created_at": "2026-11-23T10:00:00Z", "body": "no evidence here"},
                ]},
            ],
            [],
        )
        rows, searched, skipped = ledger.collect(source)
        self.assertEqual((searched, skipped, len(rows)), (2, 1, 1))
        self.assertEqual((rows[0]["status"], rows[0]["reason"]), ("malformed", "2 evidence comments; expected one"))


class FactoryTagTests(unittest.TestCase):
    def tag_for(self, created, tags):
        source = MemorySource(
            [{"repo": "ranokay/factory", "number": 5,
              "comments": [{"created_at": created, "body": receipt("1 input")}]}],
            tags,
        )
        return ledger.collect(source)[0][0]["tag"]

    def test_newest_v_tag_at_or_before_the_comment(self):
        tags = [("v0.4.0", "2026-11-22T05:41:21Z"), ("v0.5.0", "2026-11-25T20:42:04Z")]
        self.assertEqual(self.tag_for("2026-11-25T20:42:04Z", tags), "v0.5.0")
        self.assertEqual(self.tag_for("2026-11-25T20:42:03Z", tags), "v0.4.0")
        self.assertEqual(self.tag_for("2026-11-01T00:00:00Z", tags), ledger.NO_TAG)

    def test_non_v_tags_are_ignored(self):
        tags = [("v0.4.0", "2026-11-22T05:41:21Z"), ("nightly", "2026-11-24T00:00:00Z")]
        self.assertEqual(self.tag_for("2026-11-25T00:00:00Z", tags), "v0.4.0")


class ResilienceTests(unittest.TestCase):
    def test_null_comment_body_is_skipped_not_fatal(self):
        source = MemorySource(
            [{"repo": "ranokay/factory", "number": 6,
              "comments": [{"created_at": "2026-11-23T10:00:00Z", "body": None}]}],
            [],
        )
        rows, searched, skipped = ledger.collect(source)
        self.assertEqual((rows, searched, skipped), ([], 1, 1))

    def test_same_timestamp_tags_resolve_to_the_greater_name(self):
        tags = [("v0.4.1", "2026-11-22T05:41:21Z"), ("v0.4.2", "2026-11-22T05:41:21Z")]
        source = MemorySource(
            [{"repo": "ranokay/factory", "number": 7,
              "comments": [{"created_at": "2026-11-23T10:00:00Z", "body": receipt("1 input")}]}],
            tags,
        )
        self.assertEqual(ledger.collect(source)[0][0]["tag"], "v0.4.2")


class FixtureSetTests(unittest.TestCase):
    def setUp(self):
        self.rows, self.searched, self.skipped = ledger.collect(ledger.FixtureSource(FIXTURES))

    def by_pr(self):
        return {(row["repo"], row["pr"]): row for row in self.rows}

    def test_per_run_rows(self):
        self.assertEqual((self.searched, self.skipped, len(self.rows)), (12, 0, 12))
        index = self.by_pr()
        r1 = index[("ranokay/factory", 101)]
        self.assertEqual((r1["model"], r1["variant"], r1["fallback"], r1["attempts"], r1["gates"], r1["tag"]),
                          (MODEL, "max", "no", 1, 1, "v0.4.0"))
        self.assertIsNone(r1["usage"]["cache_write"])
        r2 = index[("ranokay/factory", 102)]
        self.assertEqual((r2["fallback"], r2["attempts"], r2["usage"]["cache_read"]), ("yes", 2, 1139456))
        self.assertEqual(index[("ranokay/factory", 103)]["reason"], "receipt has no cost line")
        self.assertEqual(index[("ranokay/factory", 104)]["reason"], "Token cost has no recognised usage pair")

    def test_older_bold_layout_reads_through_the_same_field_rules(self):
        row = self.by_pr()[("ranokay/factory", 69)]
        self.assertEqual((row["status"], row["fallback"], row["attempts"], row["gates"]), ("usage", "yes", 2, 1))
        self.assertEqual((row["usage"]["input"], row["usage"]["cache_read"], row["usage"]["reasoning"], row["usage"]["output"]),
                          (451637, 1139456, 5484, 1598))
        self.assertEqual(row["tag"], "v0.4.0")

    def test_attach_rendered_body_reads_as_a_receipt(self):
        row = self.by_pr()[("ranokay/factory", 110)]
        self.assertEqual((row["status"], row["model"], row["variant"], row["fallback"], row["attempts"]),
                          ("missing", MODEL, "max", "no", 1))
        self.assertEqual(row["reason"], "unavailable (the harness reports no token usage)")

    def test_a_receipt_heading_in_an_unknown_layout_is_malformed_not_no_receipt(self):
        body ="<!-- factory-evidence -->\n\n### Run receipt\n\n| Worker model | `x` |\n"
        source = MemorySource(
            [{"repo": "ranokay/factory", "number": 48,
              "comments": [{"created_at": "2026-11-23T10:00:00Z", "body": body}]}],
            [],
        )
        rows, _, _ = ledger.collect(source)
        self.assertEqual((rows[0]["status"], rows[0]["reason"]), ("malformed", "receipt has no model line"))

    def single_body_row(self, body):
        source = MemorySource(
            [{"repo": "ranokay/factory", "number": 49,
              "comments": [{"created_at": "2026-11-23T10:00:00Z", "body": body}]}],
            [],
        )
        return ledger.collect(source)[0][0]

    def test_older_layout_scan_stops_at_the_first_non_field_line(self):
        body = "\n".join([
            "<!-- factory-evidence -->",
            "**Run receipt**",
            "- Worker model: `m` (variant `v`)",
            "- Fallback used: no",
            "- Attempts: 1",
            "- Token cost: 1 input",
            "- Gates run:",
            "  - gate",
            "",
            "A later paragraph ends the receipt.",
            "- Token cost: 999 input",
        ])
        row = self.single_body_row(body)
        self.assertEqual((row["status"], row["usage"]["input"]), ("usage", 1))

    def test_an_unclosed_fence_is_not_a_fence_so_the_receipt_is_still_read(self):
        row = self.single_body_row("<!-- factory-evidence -->\n```\n" + receipt("1 input"))
        self.assertEqual((row["status"], row["usage"]["input"]), ("usage", 1))

    def test_a_receipt_heading_inside_a_code_fence_is_not_a_receipt(self):
        body = "<!-- factory-evidence -->\n```\n**Run receipt**\n```\nNo receipt here.\n"
        self.assertEqual(self.single_body_row(body)["status"], "no receipt")

    def test_marker_comment_without_a_receipt_is_no_receipt_not_malformed(self):
        row = self.by_pr()[("ranokay/factory", 108)]
        self.assertEqual((row["status"], row["reason"]), ("no receipt", "no receipt"))

    def test_unavailable_receipt_is_missing_not_zero(self):
        row = self.by_pr()[("ranokay/kumo", 7)]
        self.assertEqual(row["status"], "missing")
        self.assertTrue(all(value is None for value in row["usage"].values()))

    def test_escaped_bug_column_is_pending_in_the_table(self):
        code, out, _ = run_cli("rows")
        self.assertEqual(code, 0)
        self.assertEqual(out.count("pending #165"), 12)
        self.assertIn("no receipt (listed, excluded from statistics):", out)
        self.assertIn("ranokay/factory#108", out)

    def test_first_window_comparison(self):
        code, out, _ = run_cli("compare", "window:2026-11-20..2026-11-26", "window:2026-11-27..2026-11-29")
        self.assertEqual(code, 0)
        left = out.split("right:")[0]
        self.assertIn("Runs: 7; with usage 3; missing usage 1; malformed 2; no receipt 1", left)
        self.assertIn("input per Run: median 451,637, range 451,637 to 577,143, n=3", left)
        self.assertIn("cache_read per Run: median 1,139,456, range 1,139,456 to 45,194,496, n=3", left)
        self.assertIn("cache_write per Run: no Run reports it", left)
        self.assertIn("sum of input, cache read, cache write and output per Run: no Run reports all four components", left)
        self.assertIn("attempts per Run: median 1.5, range 1 to 2, n=4", left)
        self.assertIn("fallback rate: 2 of 4 (50%)", left)
        self.assertIn("ranokay/factory#103: receipt has no cost line", left)
        self.assertIn("ranokay/factory#108", left)

    def test_second_window_comparison(self):
        code, out, _ = run_cli("compare", "window:2026-11-20..2026-11-26", "window:2026-11-27..2026-11-29")
        right = out.split("right:")[1]
        self.assertIn("Runs: 5; with usage 3; missing usage 2; malformed 0; no receipt 0", right)
        self.assertIn("input per Run: median 2,000, range 1,000 to 3,000, n=3", right)
        self.assertIn("cache_write per Run: median 200, range 200 to 200, n=1", right)
        self.assertIn("sum of input, cache read, cache write and output per Run: median 4,250, range 4,250 to 4,250, n=1", right)
        self.assertIn("attempts per Run: median 1, range 1 to 3, n=5", right)
        self.assertIn("fallback rate: 1 of 5 (20%)", right)

    def test_two_tag_comparison(self):
        code, out, _ = run_cli("compare", "tag:v0.6.0", "tag:v0.7.0")
        left, right = out.split("right:")
        self.assertIn("Runs: 2; with usage 2; missing usage 0", left)
        self.assertIn("input per Run: median 1,500", left)
        self.assertIn("Runs: 3; with usage 1; missing usage 2", right)
        self.assertIn("input per Run: median 3,000, range 3,000 to 3,000, n=1", right)

    def test_unavailable_is_excluded_from_cost_statistics(self):
        code, out, _ = run_cli("compare", "tag:v0.7.0", "tag:v0.7.0")
        self.assertIn("cache_read per Run: median 9,000, range 9,000 to 9,000, n=1", out)
        self.assertNotIn("range 0 to", out)

    def test_bad_selectors_are_refused_with_exit_one(self):
        for bad in ("window:2026-11-26", "window:2026-11-29..2026-11-27", "tag:", "week:12"):
            code, _, err = run_cli("compare", bad, "tag:v0.7.0")
            self.assertEqual(code, 1, bad)
            self.assertIn("run-cost-ledger:", err)


if __name__ == "__main__":
    unittest.main()
