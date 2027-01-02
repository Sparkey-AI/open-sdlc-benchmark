# Three questions, answered from the API

Each answer is one `curl` command piped to [`jq`](https://jqlang.org/). The output under each command is what it printed on <!-- walkthrough-date:start -->2027-01-02<!-- walkthrough-date:end --> for edition <!-- walkthrough-edition:start -->2027-01-02<!-- walkthrough-edition:end -->; run it again for the current edition. All figures describe the sampled public GitHub repositories (see the [method](https://research.sparkey.ai/v1/benchmark/method.json)).

## 1. How long do pull requests wait for their first review, by who wrote them?

```bash
curl -s https://research.sparkey.ai/v1/benchmark/cohorts/all.json \
  | jq -r '.whole_period[] | [.author_class, .metrics.time_to_first_review_hours.p50, .metric_samples.time_to_first_review_hours.rows] | @tsv'
```

<!-- walkthrough-review-output:start -->
```text
human	5.25	382577
ai_assisted	13.41	59640
agent	1.98	10421
bot	5.79	52264
any	5.93	504902
```
<!-- walkthrough-review-output:end -->

Columns: author class, weighted median hours from opening to the first submitted review, and the reviewed pull requests behind the median. Compare the rows: AI-assisted pull requests (opened by people, with an AI tool marker) waited longest for a first review, and pull requests opened by coding agents were reviewed fastest, on a smaller sample. Only formal GitHub reviews count, so pull requests merged without one are not in these figures.

## 2. Which coding agents open the agent-authored pull requests?

```bash
curl -s https://research.sparkey.ai/v1/benchmark/agents.json \
  | jq -r '.series[] | select(.cohort == "all" and .metric == "agent_mix_share" and (.period | type) == "object") | [.label, .share, .sample.rows, .sample.repositories] | @tsv'
```

<!-- walkthrough-agents-output:start -->
```text
claude_code	0.4409	14721	317
copilot	0.2958	9873	684
devin	0.1225	7473	45
cursor	0.1074	3584	138
codex	0.0297	991	83
jules	0.0038	126	19
```
<!-- walkthrough-agents-output:end -->

Columns: agent label, weighted share of agent-authored pull requests over the whole period, sampled pull requests and repositories. The whole-period entries are the ones whose `period` is an object (`{"start", "end"}`); monthly entries carry a `YYYY-MM` string. Read the repository column with the share: a label can hold a large share that comes from few repositories. The share reflects which agents leave an identifiable account or branch marker, not overall agent use.

## 3. How many tokens does a coding-agent session use? (over MCP)

The same server that AI assistants connect to answers plain JSON-RPC over HTTP:

```bash
curl -s https://research.sparkey.ai/mcp \
  -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
  -d '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"get_session_benchmark","arguments":{"metric_ids":["tokens_per_session","tokens_per_merged_pr"],"period":"all"}}}' \
  | jq '.result.structuredContent | {edition, datasets: [.datasets[] | {dataset_name, attribution, cell: (.cells[] | select(.agent == "any") | {sample, linked_sample, metrics})}]}'
```

<!-- walkthrough-sessions-output:start -->
```json
{
  "edition": "2027-01-02",
  "datasets": [
    {
      "dataset_name": "AgentLogs",
      "attribution": "AgentLogs dataset by RISEN Lab, licensed under CC BY 4.0. https://creativecommons.org/licenses/by/4.0/",
      "cell": {
        "sample": {
          "repositories": 40252,
          "rows": 635886
        },
        "linked_sample": {
          "repositories": 577,
          "rows": 7753
        },
        "metrics": {
          "tokens_per_session": {
            "p25": 50026,
            "p50": 104707,
            "p75": 196194
          },
          "tokens_per_merged_pr": {
            "p25": 41640,
            "p50": 95411,
            "p75": 214243
          }
        }
      }
    },
    {
      "dataset_name": "SWE-chat",
      "attribution": "SWE-chat dataset by Joachim Baumann, Vishakh Padmakumar, Xiang Li, John Yang, Diyi Yang and Sanmi Koyejo (SALT-NLP), \"SWE-chat: Real-World AI Coding Sessions in the Wild\", COLM 2026, arXiv:2604.20779, licensed under ODC-By. https://opendatacommons.org/licenses/by/1-0/",
      "cell": {
        "sample": {
          "repositories": 704,
          "rows": 17407
        },
        "linked_sample": null,
        "metrics": {
          "tokens_per_session": {
            "p25": 6232,
            "p50": 25974,
            "p75": 100200
          },
          "tokens_per_merged_pr": null
        }
      }
    }
  ]
}
```
<!-- walkthrough-sessions-output:end -->

Each entry is one public session dataset. `tokens_per_session` is uncached input plus output tokens per session (prompt-cache reads and writes excluded), and `sample.rows` is the number of sessions behind it. `tokens_per_merged_pr` sums the sessions linked to a merged pull request and is null where a dataset has no such links. Quote each dataset's attribution, as above, with its figures.
