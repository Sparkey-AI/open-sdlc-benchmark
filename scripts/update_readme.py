#!/usr/bin/env python3
"""Refresh the headline figures table in README.md from the benchmark API.

Rewrites only the text between the two marker comments below. Standard library
only. Exits non-zero, leaving README.md untouched, if the API cannot be read or
the markers are missing.

    python3 scripts/update_readme.py           # rewrite README.md in place
    python3 scripts/update_readme.py --check   # exit 1 if README.md is out of date
"""

import argparse
import json
import pathlib
import sys
import urllib.request

API = "https://research.sparkey.ai/v1"
README = pathlib.Path(__file__).resolve().parent.parent / "README.md"
START = "<!-- figures:start -->"
END = "<!-- figures:end -->"
COHORT = "all"
AUTHOR_CLASSES = [
    ("human", "Human"),
    ("ai_assisted", "AI-assisted (person, with an AI tool marker)"),
    ("agent", "Coding agent"),
]


def fetch(path):
    request = urllib.request.Request(
        f"{API}/{path}", headers={"User-Agent": "open-sdlc-benchmark-readme"}
    )
    with urllib.request.urlopen(request, timeout=60) as response:
        return json.load(response)


def hours(value):
    return "n/a" if value is None else f"{value:,.2f} h"


def percent(value):
    return "n/a" if value is None else f"{value * 100:.1f}%"


def median(metric):
    return None if not metric else metric.get("p50")


def build_table():
    manifest = fetch("manifest.json")
    cohort = fetch(f"benchmark/cohorts/{COHORT}.json")
    period = cohort["period"]
    rows = {row["author_class"]: row for row in cohort["whole_period"]}
    shares = cohort["shares"]["whole_period"]

    lines = [
        f"Edition **{manifest['edition']}** (generated {manifest['generated_at']}), "
        f"cohort `{COHORT}`, pull requests from {period['start']} to {period['end']} "
        "(the last month is partial).",
        "",
        "| Pull requests by | Sampled PRs | Repositories | Merge rate "
        "| Median cycle time | Median time to first review | Median size (lines) |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]
    for key, label in AUTHOR_CLASSES:
        row = rows[key]
        metrics = row["metrics"]
        size = median(metrics.get("pr_size_lines"))
        lines.append(
            f"| {label} | {row['sample']['rows']:,} | {row['sample']['repositories']:,} "
            f"| {percent(metrics.get('merge_rate'))} "
            f"| {hours(median(metrics.get('cycle_time_hours')))} "
            f"| {hours(median(metrics.get('time_to_first_review_hours')))} "
            f"| {'n/a' if size is None else f'{size:,}'} |"
        )
    lines += [
        "",
        f"Of {shares['sample']['rows']:,} sampled non-bot pull requests in "
        f"{shares['sample']['repositories']:,} repositories, "
        f"{percent(shares['metrics']['ai_assisted_share'])} were AI-assisted and "
        f"{percent(shares['metrics']['agent_authored_share'])} were opened by a coding agent "
        "(weighted shares).",
        "",
        "These figures describe the sampled public GitHub repositories, not all of open source "
        "and not private teams. Agent attribution relies on visible markers (an agent's own "
        "account or branch convention, a co-author trailer or generated-with footer); AI use "
        "that leaves no trace is counted as human. Rates and medians are weighted; cycle time "
        "covers merged pull requests and time to first review covers reviewed ones, and each "
        "figure's own sample size is in "
        f"[`cohorts/{COHORT}.json`]({API}/benchmark/cohorts/{COHORT}.json).",
    ]
    return "\n".join(lines)


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="only report whether README.md is current")
    args = parser.parse_args()

    text = README.read_text(encoding="utf-8")
    if text.count(START) != 1 or text.count(END) != 1 or text.index(START) > text.index(END):
        sys.exit(f"{README.name}: expected one {START} before one {END}")
    try:
        table = build_table()
    except Exception as error:  # network, JSON or schema problem: leave the file alone
        sys.exit(f"could not build the figures table: {error!r}")

    head, rest = text.split(START, 1)
    _, tail = rest.split(END, 1)
    updated = f"{head}{START}\n{table}\n{END}{tail}"
    if updated == text:
        print("README.md is up to date")
        return
    if args.check:
        sys.exit("README.md figures are out of date")
    README.write_text(updated, encoding="utf-8")
    print("README.md figures updated")


if __name__ == "__main__":
    main()
