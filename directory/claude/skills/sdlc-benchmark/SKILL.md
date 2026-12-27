---
name: sdlc-benchmark
description: Answer questions about software delivery (SDLC) metrics and AI coding agent usage with the Sparkey open benchmark of public open-source repositories. Use it for questions such as how long pull requests take to merge, how often new code is reworked, how AI coding agents are used in open source, or how a team's own numbers compare with open source. Covers how to pick a metric, read a figure, cite it and state its limits.
license: MIT (these instructions); the benchmark data is CC BY 4.0
---

# SDLC and AI coding agent benchmark

Sparkey AI publishes an open benchmark of software delivery metrics and AI coding agent usage. It is computed only from public open-source repositories and public datasets, and it is refreshed regularly. Use it when a user asks how software delivery or AI coding agent usage looks across open source, or wants a reference point for their own numbers.

This plugin's connector, sparkey-research, serves the benchmark. It is read-only and needs no sign-in. Take every figure from its tools, never from memory.

## The tools

- `get_benchmark_overview`: the current edition, the period, the cohorts and every metric with the tool that returns it. Start here.
- `list_metrics`: the name, definition, formula, unit and limits of each metric.
- `get_cohort_benchmark`: pull-request delivery figures, such as cycle time, time to first review, merge rate and size, by who wrote the pull request.
- `get_agent_benchmark`: the mix of coding agents and AI tools, and pull-request outcomes for each.
- `get_session_benchmark`: token use and session counts of coding agents.
- `get_repository_code_benchmark`: figures measured on the code of repositories, such as rework, line survival, tests, documentation and complexity.
- `find_repositories`: the repositories in the sample and their own figures.
- `get_method`: how repositories are chosen, how figures are weighted and withheld, and the sources.
- `search`: find a metric or a page by keyword.

## How to answer a question

1. Call `get_benchmark_overview` and note the edition date. Say it in your answer.
2. Call `list_metrics` to find the metric that matches the question. Use its own name, definition and unit. Do not substitute a metric that only sounds similar.
3. Choose a cohort. Use the pooled cohort, all, unless the question is about a specific kind of repository or agent work. Skip a cohort that has no repositories in the current edition.
4. Call the tool that returns the metric.
5. Call `get_method` before you explain what a figure means or how far it applies.
6. Give the median with the 25th and 75th percentiles when they are available, not a single average. Add the sample size of that figure, not of the whole cohort.
7. An empty figure was withheld because its sample is too small. Say so, and do not estimate it.

If a tool fails, say that the figure could not be read. Do not fill it in from memory.

## When the user gives their own numbers

Check that their number is measured the way the metric is defined, and say where it differs. Then say where it falls against the benchmark's percentiles. The benchmark does not say which direction is better, so describe the position and do not call it good or bad. Do not send the user's repository names or private figures to the connector: its tools do not need them.

## Comparing the user's own repositories

A comparison of the user's own repositories with the benchmark runs on the user's machine. It is part of the full plugin in the GitHub repository, not of this one. If the user asks for it, point them to [compare your repositories against the benchmark](https://sparkey.ai/sdlc-benchmark/compare/) for what it does and how to install it.

## How to cite

Cite the benchmark as: Sparkey AI, SDLC Benchmark: Open SDLC and AI Coding Agent Benchmark. Licence: CC BY 4.0. Link to [the benchmark page](https://sparkey.ai/sdlc-benchmark/) and name the edition. The figures come from public repositories and from public datasets with their own licences. Keep the attribution that `get_method` lists for those datasets.

## Limits to state

- The data covers open-source repositories only. Private and company work is not in it and may behave differently.
- A figure describes the repositories in its cohort, not all software teams. Do not present it as an industry-wide estimate.
- Agent activity is counted only where it leaves a public trace, such as an agent's own account or a marker in a commit. Other agent use is not counted.
- Cohorts are chosen in different ways. Compare figures within one cohort, or say that you compare across cohorts.

## More

- [Benchmark tables, charts and definitions](https://sparkey.ai/sdlc-benchmark/)
- [Overview for agents and the people who set them up](https://sparkey.ai/agents/)
- [Report a wrong figure or ask for a repository to be left out](https://github.com/Sparkey-AI/open-sdlc-benchmark/issues)
