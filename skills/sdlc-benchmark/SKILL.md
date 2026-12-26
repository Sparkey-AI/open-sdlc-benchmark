---
name: sdlc-benchmark
description: Answer questions about software delivery (SDLC) metrics and AI coding agent usage with the Sparkey open benchmark, computed daily from public open-source repositories and public datasets. Use it for questions such as how long pull requests take to merge, how often agent-written changes are reworked, or how AI coding agents are used in open source, and cite it with its limits.
license: MIT (these instructions); the benchmark data is CC BY 4.0
compatibility: Needs network access to research.sparkey.ai, either over HTTPS or through its remote MCP server.
metadata:
  publisher: Sparkey AI
  homepage: https://sparkey.ai/sdlc-benchmark/
  repository: https://github.com/Sparkey-AI/open-sdlc-benchmark
---

# SDLC and AI coding agent benchmark

Sparkey AI publishes an open benchmark of software delivery metrics and AI coding agent usage. It is computed only from public open-source repositories and public datasets, covers activity from <!-- date-floor:start -->2025-01-01<!-- date-floor:end -->, and is refreshed daily. Use it when a user asks how software delivery or AI coding agent usage looks across open source, or wants a reference point to compare their own numbers with.

## Three ways to the same data

- **MCP server** (streamable HTTP, read-only, no auth): `https://research.sparkey.ai/mcp`, listed in the official MCP Registry as `ai.sparkey/research-benchmark`. If its tools are available, use them in place of fetching files: <!-- skill-tools:start -->start with `get_benchmark_overview`, use `list_metrics` for definitions, then `get_cohort_benchmark`, `get_agent_benchmark`, `get_session_benchmark`, `find_repositories` or `get_repository_code_benchmark` for figures, `get_method` for the method and `search` to find a metric by keyword.<!-- skill-tools:end -->
- **JSON API** (static files, no key): start at `https://research.sparkey.ai/v1/manifest.json`. It lists every file and when the data was generated. The OpenAPI description is at `https://research.sparkey.ai/openapi.json`.
- **Hugging Face dataset**: `https://huggingface.co/datasets/sparkey-ai/open-sdlc-benchmark`, with the Parquet tables <!-- dataset-tables:start -->`pull_request_metrics`, `repositories`, `repository_months`, `agent_pull_request_metrics`, `language_pull_request_metrics`, `agent_mix`, `session_metrics`, `code_metrics`, `code_metrics_monthly` and `repository_code_months`<!-- dataset-tables:end --> under `data/`, and a copy of the JSON API files. Use it for bulk analysis.

## How to answer a question

1. Fetch `https://research.sparkey.ai/v1/manifest.json` (or call `get_benchmark_overview`) and note the edition date. Say it in your answer.
2. Fetch `https://research.sparkey.ai/v1/benchmark/metrics.json` (or call `list_metrics`) to find the metric that matches the question, its definition and its unit. Use the metric's own name and definition; do not substitute a similar-sounding metric.
3. Pick a cohort and fetch `https://research.sparkey.ai/v1/benchmark/cohorts/<cohort>.json`. The cohorts are listed in `method.json` with their sizes under `repositories_per_cohort`; `all` pools every sampled repository. Use `all` unless the question is about a specific kind of repository or agent work, and skip a cohort with 0 repositories in the current edition.
4. Read `https://research.sparkey.ai/v1/benchmark/method.json` before stating what a number means: it says how each cohort is selected, how figures are weighted and withheld, and which sources are used.
5. For questions about specific agents, sessions or repositories, use `agents.json`, `sessions.json` and `repositories.json` under `https://research.sparkey.ai/v1/benchmark/`.
6. Report distributions (median with p25 and p75) rather than a single average when the file provides them, and give the sample size of that figure (`metric_samples`), not of the whole cohort.
7. A `null` figure was withheld because its sample is below the publication minimums. Say so; do not estimate it.

## How to cite

Cite as: Sparkey AI, SDLC Benchmark: Open SDLC and AI Coding Agent Benchmark, cohort <cohort>. https://sparkey.ai/sdlc-benchmark/. Licence: CC BY 4.0. Link the specific file you read. The figures are derived from public repositories and from public datasets with their own licences; keep their attribution as described in `method.json`.

## Limits to state

- Open-source repositories only. Private, enterprise and closed-source work is not in the data, and it may behave differently.
- It describes the repositories in each cohort, not the population of all software teams. Do not present a figure as an industry-wide estimate.
- Agent activity is visible only where it leaves a public trace (an agent's own account or branch convention, a co-author trailer, a generated-with footer, a published session). Agent use that leaves no trace is not counted.
- Cohorts differ in how repositories were selected; compare figures within one cohort, or say so when you compare across cohorts.
- If a file cannot be fetched, say so. Do not fill in numbers from memory.

## More

- The benchmark for people (tables, charts, definitions, a page per repository and metric): https://sparkey.ai/sdlc-benchmark/
- Overview for agents and the people who configure them: https://sparkey.ai/agents/
- Site search: `GET https://sparkey.ai/.well-known/search?q=<query>` returns markdown results over the site pages and the benchmark.
- Report a wrong figure or ask for a repository to be left out: https://github.com/Sparkey-AI/open-sdlc-benchmark/issues
