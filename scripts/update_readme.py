#!/usr/bin/env python3
"""Refresh the generated parts of README.md from the benchmark API: the badges, the headline figures
table, the usage figures and the source dataset list.

Rewrites only the text between each pair of marker comments below. Standard library
only. Exits non-zero, leaving README.md untouched, if the API cannot be read or
the markers are missing.

    python3 scripts/update_readme.py           # rewrite README.md in place
    python3 scripts/update_readme.py --check   # exit 1 if README.md is out of date
"""

import argparse
import json
import pathlib
import sys
import urllib.parse
import urllib.request

API = "https://research.sparkey.ai/v1"
README = pathlib.Path(__file__).resolve().parent.parent / "README.md"
SERVICE = API.rsplit("/", 1)[0]
PAGE = "https://sparkey.ai/sdlc-benchmark/"
USAGE_FAMILIES = 10
COHORT = "all"
AUTHOR_CLASSES = [
    ("human", "Human"),
    ("ai_assisted", "AI-assisted (person, with an AI tool marker)"),
    ("agent", "Coding agent"),
    ("bot", "Bot (dependency and automation accounts)"),
]


def fetch(path, base=API):
    request = urllib.request.Request(
        f"{base}/{path}", headers={"User-Agent": "open-sdlc-benchmark-readme"}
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
        "(weighted shares). Bots are a class of their own and are left out of these shares.",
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


def badge(label, message, colour, link):
    """A static shields.io badge; label and message are escaped as shields.io expects."""
    def part(text):
        return urllib.parse.quote(str(text).replace("-", "--").replace("_", "__"), safe="")
    return f"[![{label}: {message}](https://img.shields.io/badge/{part(label)}-{part(message)}-{colour})]({link})"


def live_badge(label, path, query, colour, link, base=API):
    """A shields.io badge that reads its value from the service whenever it is rendered, so it never ages."""
    quote = lambda text: urllib.parse.quote(text, safe="")
    image = (f"https://img.shields.io/badge/dynamic/json?url={quote(f'{base}/{path}')}"
             f"&query={quote(query)}&label={quote(label)}&color={colour}")
    return f"[![{label}]({image})]({link})"


def build_badges():
    sample = "$.shares.whole_period.sample"
    return " ".join([
        live_badge("edition", "manifest.json", "$.edition", "blue", f"{API}/manifest.json"),
        live_badge("repositories", f"benchmark/cohorts/{COHORT}.json", f"{sample}.repositories", "blue",
                   f"{API}/benchmark/repositories.json"),
        live_badge("sampled pull requests", f"benchmark/cohorts/{COHORT}.json", f"{sample}.rows", "blue", PAGE),
        live_badge("visitors, 30 days", "usage.json", "$.totals.visitors", "brightgreen",
                   f"{SERVICE}/usage.json", SERVICE),
        live_badge("requests, 30 days", "usage.json", "$.totals.requests", "brightgreen",
                   f"{SERVICE}/usage.json", SERVICE),
        badge("MCP", "remote, no sign-in", "8A2BE2",
              "https://registry.modelcontextprotocol.io/v0/servers?search=ai.sparkey/research-benchmark"),
        badge("dataset", "Hugging Face", "yellow", "https://huggingface.co/datasets/sparkey-ai/open-sdlc-benchmark"),
        badge("data", "CC BY 4.0", "lightgrey", "LICENSE-DATA"),
        badge("code", "MIT", "lightgrey", "LICENSE"),
    ])


def build_usage():
    usage = fetch("usage.json", SERVICE)
    totals = usage["totals"]
    by_interface = totals["by_interface"]
    families = [f for f in usage["families"] if f.get("visitors")][:USAGE_FAMILIES]
    lines = [
        f"In the {usage['window_days']} days to {usage['until']}, the service counted "
        f"**{totals['visitors']:,} visitors** and **{totals['requests']:,} requests**: "
        f"{by_interface.get('mcp', 0):,} over MCP, {by_interface.get('api', 0):,} to the JSON API, "
        f"{by_interface.get('a2a', 0):,} over A2A and {by_interface.get('search', 0):,} searches. "
        "The clients with the most visitors, as each names itself:",
        "",
        "| Client | Kind | Visitors | Requests |",
        "|---|---|---:|---:|",
    ]
    for family in families:
        label = str(family["label"]).replace("|", "/")
        kind = str(family.get("kind", "")).replace("_", " ")
        lines.append(f"| {label} | {kind} | {family['visitors']:,} | {family['requests']:,} |")
    lines += [
        "",
        "A visitor is an anonymous id that changes every day, summed over the days of the window, so one "
        "client returning on ten days counts ten times. Client names are self-reported by a user agent or an "
        "MCP client name. Only aggregates are kept; the live report, with every client and a daily series, is "
        f"[`usage.json`]({SERVICE}/usage.json).",
    ]
    return "\n".join(lines)


def build_datasets():
    lines = []
    for dataset in fetch("benchmark/method.json")["datasets"]:
        if not dataset.get("enabled"):
            continue
        credit = dataset.get("attribution") or f"{dataset['dataset_name']}, {dataset['licence']}"
        detail = ", ".join(
            part for part in (
                f"[dataset]({dataset['url']})" if dataset.get("url") else "",
                f"version {dataset['version']}" if dataset.get("version") else "",
                f"revision `{dataset['revision']}`" if dataset.get("revision") else "",
            ) if part
        )
        lines.append(f"- {credit}" + (f" ({detail})" if detail else ""))
    return "\n".join(lines)


SECTIONS = [("badges", build_badges), ("figures", build_table), ("usage", build_usage), ("datasets", build_datasets)]


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="only report whether README.md is current")
    args = parser.parse_args()

    text = README.read_text(encoding="utf-8")
    updated = text
    for name, build in SECTIONS:
        start, end = f"<!-- {name}:start -->", f"<!-- {name}:end -->"
        if updated.count(start) != 1 or updated.count(end) != 1 or updated.index(start) > updated.index(end):
            sys.exit(f"{README.name}: expected one {start} before one {end}")
        try:
            body = build()
        except Exception as error:  # network, JSON or schema problem: leave the file alone
            sys.exit(f"could not build the {name} section: {error!r}")
        head, rest = updated.split(start, 1)
        _, tail = rest.split(end, 1)
        updated = f"{head}{start}\n{body}\n{end}{tail}"
    if updated == text:
        print("README.md is up to date")
        return
    if args.check:
        sys.exit("README.md is out of date")
    README.write_text(updated, encoding="utf-8")
    print("README.md updated")


if __name__ == "__main__":
    main()
