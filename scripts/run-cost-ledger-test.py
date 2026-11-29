#!/usr/bin/env python3
"""Fixture tests for scripts/run-cost-ledger.py. No network: every run reads the fixture manifest."""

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


def load_rows():
    rows, searched, skipped = ledger.collect(ledger.FixtureSource(FIXTURES))
    return rows, searched, skipped


def by_pr(rows):
    return {(row["repo"], row["pr"]): row for row in rows}


def run_cli(*argv):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = ledger.main([argv[0], "--fixtures", str(FIXTURES), *argv[1:]])
    return code, out.getvalue()


class ParseCostTests(unittest.TestCase):
    def test_both_live_formats_parse_through_one_rule(self):
        status, _, parsed = ledger.parse_cost(
            "577,143 input / 22,708 output / 36,511 reasoning; 45,194,496 cache read; $0.00 (OpenCode Go plan)"
        )
        self.assertEqual(status, "usage")
        self.assertEqual(parsed, {"input": 577143, "output": 22708, "reasoning": 36511, "cache_read": 45194496})
        status, _, parsed = ledger.parse_cost(
            "451637 input + 1139456 cache-read + 5484 reasoning + 1598 output tokens; dollar cost not reported by opencode-go"
        )
        self.assertEqual(status, "usage")
        self.assertEqual(parsed, {"input": 451637, "cache_read": 1139456, "reasoning": 5484, "output": 1598})

    def test_cache_write_is_recognised(self):
        status, _, parsed = ledger.parse_cost("1 input; 2 cache write; 3 output")
        self.assertEqual((status, parsed), ("usage", {"input": 1, "cache_write": 2, "output": 3}))

    def test_unavailable_is_missing_even_with_numbers_in_reason(self):
        status, _, parsed = ledger.parse_cost("unavailable (harness reports no token usage)")
        self.assertEqual((status, parsed), ("missing", {}))

    def test_unavailable_without_parentheses_is_malformed(self):
        self.assertEqual(ledger.parse_cost("unavailable")[0], "malformed")

    def test_text_without_a_usage_pair_is_malformed(self):
        self.assertEqual(ledger.parse_cost("lots of tokens")[0], "malformed")

    def test_repeated_label_is_malformed(self):
        self.assertEqual(ledger.parse_cost("1 input; 2 input")[0], "malformed")


class RowTests(unittest.TestCase):
    def test_per_run_rows_for_the_fixture_set(self):
        rows, searched, skipped = load_rows()
        self.assertEqual((searched, skipped, len(rows)), (9, 0, 9))
        index = by_pr(rows)
        r1 = index[("ranokay/factory", 101)]
        self.assertEqual((r1["model"], r1["variant"], r1["fallback"], r1["rounds"], r1["gates"]),
                          ("opencode-go/deepseek-v4.1-flash", "max", "no", 1, 1))
        self.assertEqual(r1["tag"], "v0.4.0")
        self.assertIsNone(r1["usage"]["cache_write"])
        r2 = index[("ranokay/factory", 102)]
        self.assertEqual((r2["fallback"], r2["rounds"], r2["usage"]["cache_read"]), ("yes", 2, 1139456))

    def test_unavailable_receipt_is_missing_not_zero(self):
        row = by_pr(load_rows()[0])[("ranokay/kumo", 7)]
        self.assertEqual(row["status"], "missing")
        self.assertTrue(all(value is None for value in row["usage"].values()))

    def test_malformed_receipts_are_kept_with_a_reason(self):
        index = by_pr(load_rows()[0])
        no_cost = index[("ranokay/factory", 103)]
        self.assertEqual((no_cost["status"], no_cost["reason"]), ("malformed", "receipt has no cost line"))
        bad_cost = index[("ranokay/factory", 104)]
        self.assertEqual((bad_cost["status"], bad_cost["reason"]),
                          ("malformed", "Token cost has no recognised usage pair"))

    def test_escaped_bug_is_pending_for_every_row(self):
        rows, _, _ = load_rows()
        self.assertTrue(all(row["escaped_bug"] == "pending #165" for row in rows))


class FactoryTagTests(unittest.TestCase):
    def test_newest_tag_at_or_before_the_comment(self):
        tags = [("v0.4.0", ledger.parse_time("2026-11-22T05:41:21Z")),
                ("v0.5.0", ledger.parse_time("2026-11-25T20:42:04Z"))]
        self.assertEqual(ledger.factory_tag(ledger.parse_time("2026-11-25T20:42:04Z"), tags), "v0.5.0")
        self.assertEqual(ledger.factory_tag(ledger.parse_time("2026-11-25T20:42:03Z"), tags), "v0.4.0")
        self.assertEqual(ledger.factory_tag(ledger.parse_time("2026-11-01T00:00:00Z"), tags),
                          "none (before first tag)")


class EvidenceCommentTests(unittest.TestCase):
    def test_only_marker_comments_count_and_several_are_malformed(self):
        body = Path(FIXTURES / "r1.md").read_text()
        comments = [{"created_at": "2026-11-23T10:00:00Z", "body": "unrelated comment"},
                    {"created_at": "2026-11-23T10:00:00Z", "body": body},
                    {"created_at": "2026-11-23T11:00:00Z", "body": body}]
        rows = ledger.evidence_rows("ranokay/factory", 9, comments, [])
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["status"], rows[0]["reason"]),
                          ("malformed", "2 evidence comments; expected one"))
        self.assertEqual(ledger.evidence_rows("ranokay/factory", 10, [{"created_at": "2026-11-23T10:00:00Z", "body": "x"}], []), [])


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.rows, _, _ = load_rows()

    def stats(self, selector):
        return ledger.comparison("side", self.rows, ledger.parse_selector(selector))

    def test_two_window_comparison_first_window(self):
        text = self.stats("window:2026-11-20..2026-11-26")
        self.assertIn("Runs: 5; with usage 2; missing usage 1; malformed 2", text)
        self.assertIn("input per Run: median 514,390, range 451,637 to 577,143, n=2", text)
        self.assertIn("cache_read per Run: median 23,166,976", text)
        self.assertIn("cache_write per Run: no Run reports it", text)
        self.assertIn("sum of input, cache read, cache write and output per Run: no Run reports all four components", text)
        self.assertIn("rounds per Run: median 1, range 1 to 2, n=3", text)
        self.assertIn("fallback rate: 1 of 3 (33%)", text)
        self.assertIn("ranokay/factory#103: receipt has no cost line", text)

    def test_two_window_comparison_second_window(self):
        text = self.stats("window:2026-11-27..2026-11-29")
        self.assertIn("Runs: 4; with usage 3; missing usage 1; malformed 0", text)
        self.assertIn("input per Run: median 2,000, range 1,000 to 3,000, n=3", text)
        self.assertIn("cache_write per Run: median 200, range 200 to 200, n=1", text)
        self.assertIn("sum of input, cache read, cache write and output per Run: median 4,250, range 4,250 to 4,250, n=1", text)
        self.assertIn("rounds per Run: median 1, range 1 to 3, n=4", text)
        self.assertIn("fallback rate: 1 of 4 (25%)", text)

    def test_two_tag_comparison(self):
        left = self.stats("tag:v0.6.0")
        right = self.stats("tag:v0.7.0")
        self.assertIn("Runs: 2; with usage 2; missing usage 0", left)
        self.assertIn("input per Run: median 1,500", left)
        self.assertIn("Runs: 2; with usage 1; missing usage 1", right)
        self.assertIn("input per Run: median 3,000, range 3,000 to 3,000, n=1", right)

    def test_unavailable_is_excluded_from_cost_statistics(self):
        text = self.stats("tag:v0.7.0")
        self.assertIn("cache_read per Run: median 9,000, range 9,000 to 9,000, n=1", text)
        self.assertIn("with usage 1; missing usage 1", text)
        self.assertNotIn("range 0 to", text)

    def test_bad_selectors_are_refused(self):
        for bad in ("window:2026-11-26", "window:2026-11-29..2026-11-27", "tag:", "week:12"):
            with self.assertRaises(ledger.Refused):
                ledger.parse_selector(bad)


class CommandTests(unittest.TestCase):
    def test_rows_command_prints_the_escaped_bug_column_and_malformed_runs(self):
        code, out = run_cli("rows")
        self.assertEqual(code, 0)
        self.assertIn("pending #165", out)
        self.assertIn("malformed Runs (listed, excluded from statistics):", out)
        self.assertIn("ranokay/factory#104: Token cost has no recognised usage pair", out)

    def test_compare_command_reports_both_windows(self):
        code, out = run_cli("compare", "window:2026-11-20..2026-11-26", "window:2026-11-27..2026-11-29")
        self.assertEqual(code, 0)
        self.assertIn("left: window:2026-11-20..2026-11-26", out)
        self.assertIn("right: window:2026-11-27..2026-11-29", out)


if __name__ == "__main__":
    unittest.main()
