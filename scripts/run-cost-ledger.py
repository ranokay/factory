#!/usr/bin/env python3

import argparse
import datetime as dt
import json
import re
import statistics
import subprocess  # nosec B404
import sys
from collections import namedtuple
from pathlib import Path

MARKER = "<!-- factory-evidence -->"
FACTORY = "ranokay/factory"
DEFAULT_OWNER = "ranokay"
ESCAPED_BUG = "pending #165"
COMPONENTS = ("input", "cache_read", "cache_write", "output", "reasoning")
SUM_COMPONENTS = ("input", "cache_read", "cache_write", "output")
COMPONENT_NAMES = {
    "input": "input",
    "cache read": "cache_read",
    "cache write": "cache_write",
    "output": "output",
    "reasoning": "reasoning",
}
PAIR = re.compile(r"(\d[\d,]*)\s+(input|output|reasoning|cache[ -]read|cache[ -]write)(?![A-Za-z])", re.IGNORECASE)
UNAVAILABLE = re.compile(r"^unavailable \([^)]+\)$", re.IGNORECASE)
RECEIPT_LINES = {
    "model": re.compile(r"^- Worker model: `(.+)` \(variant `(.+)`\)$"),
    "fallback": re.compile(r"^- Fallback used: (yes|no)$"),
    "attempts": re.compile(r"^- Attempts: (\d+)$"),
    "cost": re.compile(r"^- Token cost: (.+)$"),
}
NO_TAG = "none (before first tag)"
Selector = namedtuple("Selector", "kind value text")

HELP = """\
Reads the factory-evidence comments on ranokay's PRs with gh and reports one row
per Run, or a comparison of two selections.

Selectors (for rows --select and compare LEFT RIGHT):
  window:START..END   Runs whose evidence comment was created on those UTC dates
  tag:NAME            Runs whose Factory tag in use is NAME

Factory tag in use: the newest ranokay/factory tag named v* whose creation date is
at or before the evidence comment's created_at. The creation date is the annotated
tag's tagger date; a lightweight tag, or an annotated tag without a tagger date, uses
the tagged commit's committer date. An annotated tag that points at a non-commit
object is refused. A comment before the first such tag has none.

Receipts: the Run receipt is read from the collapsed block or from the older bold
**Run receipt** block; both use the same field rules. A comment with the marker
but no receipt is reported as no receipt, separately from malformed. A receipt that
cannot be read is malformed. Both are listed by PR and excluded from statistics.

Token cost: any "<number> <label>" pair with a known label (input, output,
reasoning, cache read, cache write; commas allowed in numbers) is usage. A
Token cost that matches "unavailable (<reason>)" is missing usage. Anything else
is malformed.

Statistics: median, range (min to max) and n. Each usage component is summarized
over the Runs that report it; a component a Run does not report is not zero.
The sum is input + cache read + cache write + output, and only Runs that report
all four contribute to it. Attempts and fallback rate use every Run whose receipt
is readable and whose Token cost is usage or missing. Cost statistics exclude
missing and malformed Runs. Malformed Runs are listed, not dropped.

The search finds comments through the search index, so a comment posted seconds
ago may be missing from the result. The output prints how many PRs were searched.
"""


class Refused(Exception):
    pass


class NoReceipt(Refused):
    pass


RECEIPT_HEADING = re.compile(r"#{1,6} Run receipt|\*\*Run receipt\*\*|<summary>Run receipt</summary>")


def parse_time(value):
    return dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def parse_cost(text):
    text = text.strip()
    if text.lower().startswith("unavailable"):
        if UNAVAILABLE.match(text):
            return "missing", text, {}
        return "malformed", f"Token cost {text!r} is not unavailable (<reason>)", {}
    components = {}
    for number, label in PAIR.findall(text):
        name = COMPONENT_NAMES[re.sub(r"[ -]+", " ", label.lower())]
        if name in components:
            return "malformed", f"Token cost repeats {name}", {}
        components[name] = int(number.replace(",", ""))
    if not components:
        return "malformed", "Token cost has no recognised usage pair", {}
    return "usage", "", components


def receipt_start(lines):
    starts = []
    fenced = False
    for index, line in enumerate(lines):
        if line.startswith("```"):
            fenced = not fenced
        elif not fenced and RECEIPT_HEADING.fullmatch(line):
            starts.append(index)
    if fenced:
        starts = [index for index, line in enumerate(lines) if RECEIPT_HEADING.fullmatch(line)]
    if not starts:
        raise NoReceipt("no receipt")
    return starts[0]


def read_receipt_lines(lines, start):
    fields = {}
    gates = 0
    in_gates = False
    for line in lines[start + 1 :]:
        if line == "</details>":
            break
        if not line.strip():
            continue
        if not line.startswith("- ") and not (in_gates and line.startswith("  - ")):
            break
        if line == "- Gates run:":
            in_gates = True
            continue
        if in_gates and line.startswith("  - "):
            gates += 1
            continue
        in_gates = False
        for key, pattern in RECEIPT_LINES.items():
            match = pattern.match(line)
            if match:
                if key in fields:
                    raise Refused(f"receipt repeats {key}")
                fields[key] = match.groups()
                break
    return fields, gates


def parse_receipt(body):
    lines = body.splitlines()
    fields, gates = read_receipt_lines(lines, receipt_start(lines))
    for key in RECEIPT_LINES:
        if key not in fields:
            raise Refused(f"receipt has no {key} line")
    if gates == 0:
        raise Refused("receipt lists no gates")
    return {
        "model": fields["model"][0],
        "variant": fields["model"][1],
        "fallback": fields["fallback"][0],
        "attempts": int(fields["attempts"][0]),
        "cost": fields["cost"][0],
        "gates": gates,
    }


def factory_tag(created, tags):
    tag = NO_TAG
    for name, when in tags:
        if when <= created:
            tag = name
    return tag


def row_for(repo, number, created_at, body, tags):
    created = parse_time(created_at)
    row = {
        "repo": repo,
        "pr": number,
        "created": created,
        "tag": factory_tag(created, tags),
        "status": "malformed",
        "reason": "",
        "model": None,
        "variant": None,
        "fallback": None,
        "attempts": None,
        "gates": None,
        "usage": {name: None for name in COMPONENTS},
    }
    try:
        receipt = parse_receipt(body)
    except NoReceipt as error:
        row["status"] = "no receipt"
        row["reason"] = str(error)
        return row
    except Refused as error:
        row["reason"] = str(error)
        return row
    status, detail, usage = parse_cost(receipt["cost"])
    row.update(
        status=status,
        model=receipt["model"],
        variant=receipt["variant"],
        fallback=receipt["fallback"],
        attempts=receipt["attempts"],
        gates=receipt["gates"],
        reason=detail,
    )
    row["usage"].update({name: usage.get(name) for name in COMPONENTS})
    return row


def evidence_rows(repo, number, comments, tags):
    evidence = [comment for comment in comments if (comment["body"] or "").lstrip().startswith(MARKER)]
    if not evidence:
        return []
    if len(evidence) > 1:
        row = row_for(repo, number, evidence[0]["created_at"], "", tags)
        row["status"] = "malformed"
        row["reason"] = f"{len(evidence)} evidence comments; expected one"
        return [row]
    return [row_for(repo, number, evidence[0]["created_at"], evidence[0]["body"] or "", tags)]


def collect(source):
    tags = sorted(
        ((name, when) for name, when in source.tags() if name.startswith("v")),
        key=lambda tag: (tag[1], tag[0]),
    )
    rows = []
    skipped = 0
    searched = source.pull_requests()
    for pr in searched:
        found = evidence_rows(pr["repo"], pr["number"], source.comments(pr["repo"], pr["number"]), tags)
        if not found:
            skipped += 1
        rows.extend(found)
    rows.sort(key=lambda row: row["created"])
    return rows, len(searched), skipped


class GhSource:
    def __init__(self, owner):
        self.owner = owner

    def _lines(self, args):
        command = ["gh", "api", *args]
        result = subprocess.run(command, capture_output=True, text=True)  # nosec B603 B607  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit.dangerous-subprocess-use-audit
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip() or f"exit {result.returncode}"
            raise Refused(f"gh api {' '.join(args)} failed: {detail}")
        return [line for line in result.stdout.splitlines() if line.strip()]

    def _one(self, args):
        lines = self._lines(args)
        if not lines:
            raise Refused(f"gh api {' '.join(args)} returned nothing")
        return lines[0]

    def pull_requests(self):
        query = f'"factory-evidence" in:comments user:{self.owner}'
        lines = self._lines(
            [
                "-X",
                "GET",
                "search/issues",
                "-f",
                f"q={query}",
                "-f",
                "per_page=100",
                "--paginate",
                "--jq",
                '{incomplete: .incomplete_results, items: [.items[] | select(.pull_request) | {repo: (.repository_url | sub("https://api.github.com/repos/"; "")), number}]} | tojson',
            ]
        )
        found = []
        for line in lines:
            page = json.loads(line)
            if page["incomplete"] is True:
                raise Refused("GitHub returned incomplete search results; narrow the search and rerun")
            found.extend(page["items"])
        return found

    def comments(self, repo, number):
        lines = self._lines(
            ["--paginate", f"repos/{repo}/issues/{number}/comments", "--jq", ".[] | {created_at, body} | tojson"]
        )
        return [json.loads(line) for line in lines]

    def tags(self):
        refs = self._lines(
            [
                "--paginate",
                f"repos/{FACTORY}/git/refs/tags",
                "--jq",
                '.[] | {name: (.ref | sub("refs/tags/"; "")), type: .object.type, sha: .object.sha} | tojson',
            ]
        )
        tags = []
        for line in refs:
            ref = json.loads(line)
            if ref["type"] == "tag":
                annotated = json.loads(self._one([f"repos/{FACTORY}/git/tags/{ref['sha']}", "--jq", '{date: .tagger.date, type: .object.type, commit: .object.sha} | tojson']))
                if annotated["type"] != "commit":
                    raise Refused(f"tag {ref['name']} points at a {annotated['type']}; expected a commit")
                when = annotated["date"] or self._commit_date(annotated["commit"])
            else:
                when = self._commit_date(ref["sha"])
            tags.append((ref["name"], parse_time(when)))
        return tags

    def _commit_date(self, sha):
        return self._one([f"repos/{FACTORY}/git/commits/{sha}", "--jq", ".committer.date"])


class FixtureSource:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.manifest = json.loads((self.directory / "manifest.json").read_text())

    def pull_requests(self):
        return [{"repo": pr["repo"], "number": pr["number"]} for pr in self.manifest["pull_requests"]]

    def comments(self, repo, number):
        for pr in self.manifest["pull_requests"]:
            if pr["repo"] == repo and pr["number"] == number:
                body = (self.directory / pr["body"]).read_text()
                return [{"created_at": pr["created_at"], "body": body}]
        raise Refused(f"fixture has no PR {repo}#{number}")

    def tags(self):
        return [(tag["name"], parse_time(tag["date"])) for tag in self.manifest["tags"]]


def parse_selector(text):
    kind, _, value = text.partition(":")
    if kind == "window":
        first, sep, last = value.partition("..")
        if not sep:
            raise Refused(f"window selector needs START..END, got {text!r}")
        try:
            start, end = dt.date.fromisoformat(first), dt.date.fromisoformat(last)
        except ValueError:
            raise Refused(f"window dates must be YYYY-MM-DD, got {text!r}")
        if start > end:
            raise Refused(f"window starts after it ends, got {text!r}")
        return Selector("window", (start, end), text)
    if kind == "tag" and value:
        return Selector("tag", value, text)
    raise Refused(f"selector must be window:START..END or tag:NAME, got {text!r}")


def in_selection(row, selector):
    if selector.kind == "window":
        start, end = selector.value
        return start <= row["created"].date() <= end
    return row["tag"] == selector.value


def num(value):
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.1f}"


def summarize(values):
    if not values:
        return None
    return {"n": len(values), "median": statistics.median(values), "min": min(values), "max": max(values)}


def describe(summary, empty):
    if summary is None:
        return empty
    return f"median {num(summary['median'])}, range {num(summary['min'])} to {num(summary['max'])}, n={summary['n']}"


def table(headers, rows):
    widths = [max(len(str(cell)) for cell in column) for column in zip(headers, *rows)] if rows else [len(h) for h in headers]

    def line(cells):
        return "  ".join(str(cell).ljust(width) for cell, width in zip(cells, widths)).rstrip()

    return "\n".join([line(headers), line(["-" * width for width in widths]), *[line(row) for row in rows]])


def cell(row, component):
    if row["status"] == "malformed":
        return "malformed"
    if row["status"] == "missing":
        return "missing"
    if row["status"] == "no receipt":
        return "no receipt"
    value = row["usage"][component]
    return "not reported" if value is None else f"{value:,}"


def rows_table(rows):
    headers = ["Repository", "PR", "Factory tag", "Model", "Variant", "Fallback", "Attempts", "Gates",
                "Input", "Cache read", "Cache write", "Output", "Reasoning", "Escaped bug", "Status"]
    body = []
    for row in rows:
        body.append([
            row["repo"],
            f"#{row['pr']}",
            row["tag"],
            row["model"] or "-",
            row["variant"] or "-",
            row["fallback"] or "-",
            row["attempts"] if row["attempts"] is not None else "-",
            row["gates"] if row["gates"] is not None else "-",
            cell(row, "input"),
            cell(row, "cache_read"),
            cell(row, "cache_write"),
            cell(row, "output"),
            cell(row, "reasoning"),
            ESCAPED_BUG,
            row["status"],
        ])
    return table(headers, body)


def malformed_lines(rows):
    return [f"  {row['repo']}#{row['pr']}: {row['reason']}" for row in rows if row["status"] == "malformed"]


def no_receipt_lines(rows):
    return [f"  {row['repo']}#{row['pr']}" for row in rows if row["status"] == "no receipt"]


def comparison(label, rows, selector):
    selected = [row for row in rows if in_selection(row, selector)]
    usage = [row for row in selected if row["status"] == "usage"]
    missing = [row for row in selected if row["status"] == "missing"]
    malformed = [row for row in selected if row["status"] == "malformed"]
    no_receipt = [row for row in selected if row["status"] == "no receipt"]
    parsed = [row for row in selected if row["status"] in ("usage", "missing")]
    lines = [
        f"{label}: {selector.text}",
        f"  Runs: {len(selected)}; with usage {len(usage)}; missing usage {len(missing)}; "
        f"malformed {len(malformed)}; no receipt {len(no_receipt)}",
    ]
    for component in COMPONENTS:
        summary = summarize([row["usage"][component] for row in usage if row["usage"][component] is not None])
        lines.append(f"  {component} per Run: {describe(summary, 'no Run reports it')}")
    complete = [row for row in usage if all(row["usage"][name] is not None for name in SUM_COMPONENTS)]
    total = summarize([sum(row["usage"][name] for name in SUM_COMPONENTS) for row in complete])
    lines.append(
        "  sum of input, cache read, cache write and output per Run: "
        + describe(total, "no Run reports all four components")
    )
    lines.append(f"  attempts per Run: {describe(summarize([row['attempts'] for row in parsed]), 'no Run has a readable receipt and Token cost')}")
    fallback_count = sum(1 for row in parsed if row["fallback"] == "yes")
    rate = f"{fallback_count} of {len(parsed)} ({fallback_count / len(parsed):.0%})" if parsed else "no Run"
    lines.append(f"  fallback rate: {rate}")
    if malformed:
        lines.append("  malformed Runs (excluded from statistics):")
        lines.extend("  " + line for line in malformed_lines(malformed))
    if no_receipt:
        lines.append("  no receipt (excluded from statistics):")
        lines.extend("  " + line for line in no_receipt_lines(no_receipt))
    return "\n".join(lines)


def main(argv=None):
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--owner", default=DEFAULT_OWNER, help="GitHub owner whose PRs are searched")
    common.add_argument("--fixtures", help=argparse.SUPPRESS)
    raw = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(
        description="Read-only Run cost ledger from factory-evidence comments.",
        epilog=HELP,
        formatter_class=raw,
    )
    sub = parser.add_subparsers(dest="command", required=True)
    rows_cmd = sub.add_parser("rows", parents=[common], help="one row per Run", formatter_class=raw, epilog=HELP)
    rows_cmd.add_argument("--select", help="limit to window:START..END or tag:NAME")
    compare_cmd = sub.add_parser("compare", parents=[common], help="compare two selections", formatter_class=raw, epilog=HELP)
    compare_cmd.add_argument("left", help="window:START..END or tag:NAME")
    compare_cmd.add_argument("right", help="window:START..END or tag:NAME")
    args = parser.parse_args(argv)
    try:
        source = FixtureSource(args.fixtures) if args.fixtures else GhSource(args.owner)
        rows, searched, skipped = collect(source)
        if args.command == "rows":
            selected = rows
            if args.select:
                selector = parse_selector(args.select)
                selected = [row for row in rows if in_selection(row, selector)]
            print(f"searched {searched} PRs; {skipped} without an evidence comment")
            print(rows_table(selected))
            malformed = malformed_lines(selected)
            if malformed:
                print("malformed Runs (listed, excluded from statistics):")
                print("\n".join(malformed))
            no_receipt = no_receipt_lines(selected)
            if no_receipt:
                print("no receipt (listed, excluded from statistics):")
                print("\n".join(no_receipt))
        else:
            left, right = parse_selector(args.left), parse_selector(args.right)
            print(f"searched {searched} PRs; {skipped} without an evidence comment")
            print(comparison("left", rows, left))
            print(comparison("right", rows, right))
    except Refused as error:
        print(f"run-cost-ledger: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
