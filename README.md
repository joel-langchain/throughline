# Throughline

[![CI](https://github.com/joel-langchain/throughline/actions/workflows/ci.yml/badge.svg)](https://github.com/joel-langchain/throughline/actions/workflows/ci.yml)

_Find the thread through the week's AI noise._

A weekly AI-news agent. It reads across the week's writing and returns **one
cited report**: what actually happened, where the market is moving, and what's
worth paying attention to. It cuts through volume the way a small editorial team
would — an editor delegates each topic to a researcher, then synthesises the
results.

Every report, and how each run went, is on the
[dashboard](https://joel-langchain.github.io/throughline/).

## A week of Throughline

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/week-dark.svg">
  <img alt="Throughline's week: the Monday report, a trend check, a scan and heartbeat each weekday, and a Saturday memory tidy, linked by shared memory that each run reads and writes" src="docs/week-light.svg">
</picture>

No job calls another. Each one leaves something in shared memory (saved news,
the coverage ledger, the watch list, site ratings) that a later job reads, so
the week builds up to the next Monday report. Times are UTC.
[How it works](https://joel-langchain.github.io/throughline/how.html) on the
dashboard plays through the week step by step and shows what each part did in a
real week.

## Built as four loops

Throughline is built as **four nested loops of agent engineering**, each one
wrapping the last (framing from LangChain's
[Art of Loop Engineering](https://www.langchain.com/blog/the-art-of-loop-engineering)).
It's worth designing for all four from the start, even the ones you build later.
[How Throughline works](docs/design.md) covers each loop in full.

| Loop | What it does | Status |
| --- | --- | --- |
| **1 · Agent loop** | Editor clusters the week into topics; parallel researchers gather sources; synthesise one cited report | ✅ built |
| **2 · Verification loop** | Verifier checks claims against their sources, re-researches gaps, drops what can't be backed; deterministic citation numbering | ✅ built |
| **3 · Event loop** | Deployed on LangGraph Platform; a weekly cron runs it unattended and delivers the report to Slack | ✅ live |
| **4 · Improvement loop** | Golden-set evals gate every change in CI; every production run scores itself on quality and health, and posts a Slack alert when it needs a person; reuse via assistants next | 🛠 building |

---

It is also becoming a **persistent agent**: it works toward a standing goal
([goal.md](goal.md)), checks its storylines on weekdays and posts a mid-week note
when one moves, answers questions in Slack, keeps and tidies its own memory, and
is measured by reader reactions. The [roadmap](docs/roadmap.md#persistent-agent)
maps this to the 12 concepts of persistent agents.

## Docs

| Page | What it covers |
| --- | --- |
| [How it works](docs/design.md) | the four loops, memory, verification, scoring, and alerts |
| [How it works, step by step](https://joel-langchain.github.io/throughline/how.html) | the week and the Monday report as diagrams you can play through, with a real week's data |
| [Deploying](docs/deploy.md) | LangSmith Deployments, Slack, the dashboard, the spend cap, the kill switch, Managed Agents, and self-hosting |
| [Roadmap](docs/roadmap.md) | every item done and open, as the record of progress |

## Setup

```bash
cd throughline
cp .env.example .env      # then fill in TAVILY_API_KEY and ANTHROPIC_API_KEY
uv sync
```

## Run locally

```bash
uv run python -m throughline.run            # auto-approve (default)
uv run python -m throughline.run --review   # pause for human review on risk
```

By default the run is unattended: if the report trips a risk signal it is
auto-approved and the reason is logged. Pass `--review` (or set
`THROUGHLINE_REVIEW=1`) to decide interactively.

The finished report lands in `output/report.md`, with a dated copy in
`output/reports/<YYYY-MM-DD>.md` so past weeks accumulate. Each researcher's raw
archive is mirrored under `output/research/<topic>/`, and cross-week memory lives
in `memory/`. The agent sees that memory under `/memories/`; a host that keeps
memory elsewhere sets `THROUGHLINE_MEMORY_PREFIX` (LangSmith Managed Agents keeps
only `/memories/agent/`).

## Tests

```bash
uv run pytest        # offline golden-eval gate + delivery/config/graph tests
uv run ruff check .  # lint
```

The suite runs offline in a few seconds with no API keys, and CI runs it on every
push and pull request. It includes the golden-eval gate: a frozen week with
planted defects, where each defect must be caught by exactly its evaluator. Each
merge to main is also recorded as an experiment on the `throughline-golden`
dataset in LangSmith. [Running the evals and tests](docs/design.md#running-the-evals-and-tests)
has the details.

### Where things live

| Path | What |
| --- | --- |
| `agent.py` | the editor, its three subagents, and the graph |
| `tools.py` | Tavily search, with transport retries and non-raising failures |
| `quarantine.py` | archives each search result verbatim, in code |
| `schemas.py` | the typed contracts subagents reply with |
| `scoring.py` | reference-free report scorers (shared by CI and production) |
| `monitoring.py` | scores each finished run onto its trace |
| `citations.py` | deterministic global citation numbering |
| `delivery.py` | Slack summary + threaded report |
| `evals/` | the golden set and its LangSmith harness (dev only, not installed) |
| `goal.md` | the standing goal every output works toward |
| `reader_notes.md` | reviewed reader notes the editor reads |
| `docs/` | how it works, deploying, and the roadmap |

## Deploy

The deployable graph is `throughline.agent:agent`, declared in
[langgraph.json](langgraph.json). [Deploying](docs/deploy.md) covers:

- [LangSmith Deployments](docs/deploy.md#deploy-your-own), from the CLI or from
  GitHub, with model calls direct or through the LLM Gateway
- the dashboard, Slack delivery, asks and reactions in Slack, the weekly
  schedule, and the kill switch
- the [spend cap](docs/deploy.md#spend-cap) on the Gateway key
- [LangSmith Managed Agents](docs/deploy.md#deploy-on-langsmith-managed-agents-beta) (beta)
- [self-hosting](docs/deploy.md#self-host-on-your-own-infra), from plain Python to
  your own server

## Roadmap

What is open, by loop. The [full roadmap](docs/roadmap.md) keeps every done item
as the record of progress.

- **Verification:** site ratings as reviewed knowledge, proposed as a pull
  request on `sources.toml` instead of written straight to the Store
- **Event:** run on LangSmith Managed Agents beside the current deployment; email
  digest; LinkedIn posting via MCP; the dashboard on a custom domain
- **Improvement:** LangSmith Engine on the weekly traces, with fixes that must
  pass the golden set; reuse via assistants; forecasting; market-movement
  analysis; chat with the week
- **Persistent agent:** an Engine goal on the reader ratings; Slack and GitHub
  tokens moved into LangSmith once Tool Gateway can carry them

## Notes on safety

- The agent runs on the default ephemeral StateBackend — it never writes to your
  real filesystem. The runner copies files out of agent state with a
  path-traversal guard.
- Web-search text is untrusted; keep that in mind before rendering it anywhere.
  The quarantined archive is raw search output, so treat it as untrusted too, and
  Slack delivery disables link unfurling for the same reason.
- A research folder name coming from the model is normalised to a single path
  segment before it is used, so it cannot escape `/research/`.
- Reader notes are public input: anyone with the dashboard open can leave one.
  They reach the editor only after review and merge, and the review issue shows
  them as code so their links and mentions stay inert.
- Secrets stay in environment variables. Delivery and run scoring log outcomes
  only — never a token, a webhook URL, or an API key.

## License

MIT — see [LICENSE](LICENSE). Take it, run it, build on it.
