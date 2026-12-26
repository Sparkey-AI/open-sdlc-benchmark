# Sparkey SDLC Benchmark plugin

Adds the read-only remote MCP server of the open SDLC Benchmark (`https://research.sparkey.ai/mcp`, no account or sign-in) and the `sdlc-benchmark` skill, which explains how to answer and cite benchmark questions and can compare your own repositories with the benchmark.

Install in Claude Code:

```bash
claude plugin marketplace add Sparkey-AI/open-sdlc-benchmark
claude plugin install sparkey-sdlc-benchmark@sparkey
```

Then ask, for example, "compare this repository against the benchmark" or "compare all my repositories against the benchmark". The skill runs a bundled script (Python 3.9+ and git) that finds and measures the repositories on your machine and writes a report, with charts when there are several. It first shows you a plan: what would be measured and which hosts would be contacted. The script sends nothing about your repositories to the benchmark. It downloads public benchmark files from `research.sparkey.ai`, through the HTTPS proxy if your environment sets one, and reads pull requests through your own `gh` from the host of the repository's remote, github.com unless you pass `--github-host`. Claude reads the report. To run the script yourself:

```bash
python3 -E skills/sdlc-benchmark/scripts/compare_repository.py path/to/your/repository --out ~/benchmark-report.md
python3 -E skills/sdlc-benchmark/scripts/compare_repository.py --discover ~/code --out ~/benchmark-report.html
```

Full instructions: [sparkey.ai/sdlc-benchmark/compare](https://sparkey.ai/sdlc-benchmark/compare/).

Figures, method and other ways to use the benchmark: [repository README](https://github.com/Sparkey-AI/open-sdlc-benchmark#readme) and [sparkey.ai/sdlc-benchmark](https://sparkey.ai/sdlc-benchmark/).

The skill in this folder, script included, is a copy of [`skills/sdlc-benchmark`](../../skills/sdlc-benchmark) at the repository root; change both together.
