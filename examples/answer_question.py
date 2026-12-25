"""How long do coding-agent pull requests take to merge, compared with people's? Standard library only."""
import json, urllib.request

API = "https://research.sparkey.ai/v1"
get = lambda path: json.load(urllib.request.urlopen(f"{API}/{path}", timeout=60))

edition = get("manifest.json")["edition"]
cohort = get("benchmark/cohorts/all.json")
for row in cohort["whole_period"]:
    if row["author_class"] in ("human", "ai_assisted", "agent"):
        cycle = row["metrics"]["cycle_time_hours"]
        merged = row["metric_samples"]["cycle_time_hours"]
        print(f"{row['author_class']:>11}: median {cycle['p50']:6.2f} h (p25 {cycle['p25']}, p75 {cycle['p75']}), "
              f"{merged['rows']:,} merged PRs in {merged['repositories']:,} repos")
print(f"Source: Sparkey AI SDLC Benchmark, edition {edition}, cohort all, CC BY 4.0")
