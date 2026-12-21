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

## Built as four loops

Throughline is built as **four nested loops of agent engineering**, each one
wrapping the last (framing from LangChain's
[Art of Loop Engineering](https://www.langchain.com/blog/the-art-of-loop-engineering)).
It's worth designing for all four from the start, even the ones you build later.

| Loop | What it does | Status |
| --- | --- | --- |
| **1 · Agent loop** | Editor clusters the week into topics; parallel researchers gather sources; synthesise one cited report | ✅ built |
| **2 · Verification loop** | Verifier checks claims against their sources, re-researches gaps, drops what can't be backed; deterministic citation numbering | ✅ built |
| **3 · Event loop** | Deployed on LangGraph Platform; a weekly cron runs it unattended and delivers the report to Slack | ✅ live |
| **4 · Improvement loop** | Golden-set evals gate every change in CI; every production run scores itself on quality and health, and posts a Slack alert when it needs a person; reuse via assistants next | 🛠 building |

---

## Loop 1 — the agent loop

The editor (a strong model) clusters the week's writing into the topics that
emerge from the data, then delegates each to its own researcher **in parallel**,
each in an **isolated context**. Bulky raw search text is quarantined in each
researcher's scratch folder so it never floods the editor's context. The archive
is written **by the host, not the model**: a middleware captures each search
result exactly as the tool returned it, so the evidence the verifier checks is
what the researcher actually saw rather than its retelling of it.

```mermaid
flowchart TD
    MEM[(Cross-week memory<br/>coverage ledger)] --> B
    A[Scan the week's<br/>AI writing] --> B{Editor clusters topics,<br/>tags NEW vs DEVELOPING,<br/>drops pure repeats}
    B --> R1[Researcher<br/>Topic 1]
    B --> R2[Researcher<br/>Topic 2]
    B --> R3[Researcher<br/>Topic 3]
    subgraph G [Two rules every researcher holds to]
        direction LR
        Q1[Reputable, independent<br/>sources only]
        Q2[No reworded<br/>press releases]
    end
    R1 -.-> G
    R2 -.-> G
    R3 -.-> G
    R1 --> V{Citation verifier<br/>claims match<br/>the cited sources?}
    R2 --> V
    R3 --> V
    V -->|gap found| B
    V -->|verified| S[Editor drops SKIPs, then<br/>synthesises ONE cited report]
    S --> HITL{Risk signals?<br/>sensitive terms,<br/>thin sourcing}
    HITL -->|yes| HR([Human review, opt-in<br/>approve · edit · reject<br/>else auto-approve])
    HITL -->|no| FP
    HR --> FP{Final-pass reviewer<br/>whole-report coherence,<br/>style + governance}
    FP -->|revise| S
    FP -->|approve| RN[Renumber citations in-graph<br/>to a global 1..N sequence]
    FP -->|approve| U[(Update memory<br/>for next week)]
    RN --> D[Deliver: report.md,<br/>dated archive, Slack]
    D --> SC[Score the run onto its trace<br/>report quality + run health]
    U -.->|next week| MEM
```

### The two rules the system holds to

1. **Reputable, independent sources only** — researchers and analysts, not vendor
   blogs. Company posts are treated as claims, not facts. Known press-release /
   wire domains and non-sources (social posts, profiles, the search provider's
   own pages) are dropped from search results before a researcher ever sees
   them (`sources.toml`).
2. **No reworded press releases** — if a topic's only substance is a reworded
   announcement, the researcher returns `SKIP` and it doesn't go in the report.

### Cross-week memory (the agent's context)

Throughline remembers what it has already covered, so the weeks build on each
other instead of repeating. Before each run the editor reads a running coverage
ledger; when it clusters the week it tags every topic **NEW** or **DEVELOPING**,
drops pure repeats, and for a developing storyline leads with *what actually
changed*. After the run it updates its own memory.

Memory is just files under the agent path `/memories/` (the deepagents
convention): `coverage.md` (the running ledger) and `this-week.json` (a
structured record of the latest week). Locally the runner mirrors `/memories/`
to the `memory/` folder either side of a run; on a deployment that same path is
routed to a persistent `StoreBackend` (via a `CompositeBackend`) with **no change**
to the agent's prompt or paths — see [Loop 3](#loop-3--the-event-loop).

The ledger only grows, since the editor adds a week and removes nothing, and it
stays in the editor's context for the whole run. So a weekly tidy pass
(**memory upkeep**, in Loop 3) keeps it to the last six weeks as written plus one
line per older storyline.

---

## Loop 2 — the verification loop

Once researchers report back, the editor drops the `SKIP`s (the quality gate),
then each kept topic is checked before it can reach the report:

- **Citation verification** — a verifier subagent checks each kept topic's claims
  against its quarantined sources. On a `FLAG`, it re-dispatches the researcher to
  close the gap and re-verifies (a bounded re-research loop); any claim that still
  can't be backed is dropped.
- **Corroboration per claim** — being in a source is not enough. The verifier
  grades every cited claim `PRIMARY` (the paper, the filing, the organisation's
  own announcement of what it did), `CORROBORATED` (two independent sources; a
  republished story counts once), `SINGLE_SOURCE`, or `UNSUPPORTED`, using any
  archived result, cited or not. A single-source claim is left out of the report
  rather than re-researched, so grading adds no searches to a run; only an
  unsupported claim sends a topic back, as before, and code derives that verdict
  from the grades. Reliability is judged per claim rather than by a list of
  trusted sites, and each run records the share of claims that held up.
- **Learned site ratings** — every new site a search returns is rated once by
  kind (official, news, analysis, reference, aggregator, social, marketing) in
  the background while researchers work, and the rating is kept across weeks in
  the LangGraph store. A `CORROBORATED` claim needs two different sites, at least
  one not an aggregator, social, or marketing site; otherwise it becomes
  `SINGLE_SOURCE` and is left out. `sources.toml` overrides the ratings, and a
  site with no rating yet gets the benefit of the doubt. At most 300 new sites
  are rated per run.
- **Cost controls** — each subagent task gets 100 model calls with tools. A task
  that reaches the budget has its tools switched off and returns its result from
  what it has found; a verifier grades any claim it did not finish as
  `SINGLE_SOURCE`, so the claim is left out with no extra research. Normal tasks
  stay well under the budget; the tasks that reach it are stuck in a tool loop,
  which is what made the expensive runs expensive. Every model call is also
  priced as it happens, and a run that costs more than $15 sends an alert. Both
  numbers are in `sources.toml`.
- **Evidence captured in code, not by asking** — the archive the verifier reads
  is written by a middleware, one file per search, exactly as the search tool
  returned it. Asking the researcher to paste its sources verbatim did not hold:
  it summarised them in its own words, so the verifier was checking claims
  against a paraphrase of the evidence and calling that verification.
- **Typed verdicts** — every subagent reply gates a decision (keep or drop a
  topic, re-research or not, revise or publish), so each is a validated field
  rather than a line of prose the editor has to parse. A dropped colon used to be
  a silently wrong decision; an omitted verdict is now an error.
- **Final-pass review** — a reviewer reads the assembled report end to end and
  `APPROVE`s or `REVISE`s for whole-report coherence, style, and governance.
- **Logic check** — alongside the reviewer, a narrow judge does the arithmetic on
  derived figures, sets the editor's uncited sentences against the cited ones,
  and holds each heading against its section. It starts when the report is
  written, so it overlaps the review, and each finding quotes the report and
  turns the verdict into `REVISE`. See `src/throughline/logic_check.py`.
- **Human-in-the-loop (opt-in)** — when the report trips a risk signal (sensitive
  terms, thin sourcing, or the editor's own uncertainty) it can pause for a human
  to approve / edit / reject. Off by default so unattended runs never block; clean
  weeks publish untouched.
- **Deterministic citation numbering** — the editor cites each claim by source
  URL and a step **inside the graph** assigns a global `1..N` sequence, rebuilding
  the Sources list into a guaranteed 1:1 mapping. Numbering is mechanical work
  taken out of the model (where it used to drift), and running it in-graph means a
  headless run finalises its own report — no host post-processing.

---

## Loop 3 — the event loop

Deploying wraps the graph in the full LangGraph Server API — assistants, threads,
runs, **crons**, and the Store — so a schedule (or an external event) can run the
whole workflow without you. You don't build the scheduler; you deploy and it comes
with it.

On a deployment the agent differs from a local run in three deliberate ways, all
handled in `build_agent` — the prompt and paths stay identical:

- **Persistent memory** — `/memories/` is backed by the platform's Store, so weeks
  build on each other across scheduled runs with no local disk.
- **Unattended** — the human-review interrupt is off, so a risk-flagged report is
  auto-finalised rather than pausing forever with no human to resume it. The risk
  checks and in-graph citation renumbering still run.
- **Today's date, injected in-graph** — the report title and the week-keyed memory
  need the current date, which a model doesn't know. A middleware supplies it at
  run time, so a cron created once dates each week correctly. Every subagent gets
  it too: a researcher left to guess the year searched for "… solution 2024" in
  2026.

**The weekday scan.** A second graph in the same deployment, `weekday_scan`, runs
Tuesday to Saturday at 06:00 UTC. It makes the Monday scan's searches over the past
day and saves the results in the Store, one entry per day. It calls no model and
posts nothing. On Monday the scan mixes the saved days into its own results, taking
one item at a time from Monday's list and from each saved day, newest first, and
keeps as many items as Monday found on its own. So the week is not one Monday
snapshot, and the editor's input is no longer than before. With no saved days the
scan is exactly what it was.

**The heartbeat.** After the weekday scan saves its day, the same run checks the
storylines from the latest report (the newest week in the coverage ledger). One
Haiku call reads the day's stories against that list and marks a storyline as
moved only when a story names something its summary names, such as the same
company, product, bill, or event. A story on the same broad topic does not count.
It can also set a date to check back, such as a vote or a launch, at most 30 days
ahead; on that date the run searches for the storyline by name before the check.
When a storyline moves, it posts one short mid-week note to Slack and adds the dated
note, with its source link, to the watch list. The list is saved in the Store and
published to the dashboard as `data/watching.json`, which the dashboard shows as
"What we're watching". On a quiet day it posts nothing and publishes nothing. A new
Monday report starts the list again, keeping only items still waiting on a
check-back date. The notes come from web pages, so the dashboard shows them as plain
text and links only to https addresses. It does not touch the Monday run or the
coverage ledger. The kill switch stops it too.

**Memory upkeep ("dreaming").** A third graph, `dream`, runs on Saturday at 08:00
UTC and tidies the coverage ledger. It merges a week's second editions, sorts the
weeks by date, and keeps the newest six weeks line for line. One Sonnet call folds
the older weeks into storylines, one line each with the weeks it ran and where it
last stood; when a later line updates an earlier one, only the later fact is kept.
The lines are numbered, and the answer must place every line in exactly one
storyline, or it is asked once more and then refused. The weeks of each storyline
are worked out from its lines, not taken from the model. A storyline marked ENDED
has concluded, or has had no line for eight weeks and does not continue in the
recent weeks. At most 30 are kept. The old ledger is saved in the Store first (the
last eight copies, in `("throughline", "memory_backups")`), and if any check or the
model call fails the ledger is left as it was. It posts nothing and touches nothing
else. On the ledger as of December 2026 it took 125 lines to 70, about a third
shorter, and the size now stays about the same from week to week. The kill switch
stops it too.

**Nothing one failure can kill.** An unattended run has nobody to retry it, and a
tool call that raises is fatal to the whole graph — the exception climbs out of
the subagent, through the editor's delegation, and ends the run with no report.
That is exactly how one dropped connection to the search provider destroyed a
week. Three layers now stand in the way: the search session retries transient
transport failures (including `POST`, which the default policy skips), a failed
search returns an error result the model can act on instead of raising, and a
crashed subagent is retried once and then reported to the editor as a topic to
drop. Dependencies are pinned to the minor the tests ran against, because the
platform builds from `pyproject.toml` rather than the lockfile.

**Delivery.** Each finished run posts the report to Slack when Slack is configured
— so a scheduled run lands somewhere readable without a laptop. With a bot token
it posts a **short summary to the channel** (title, the week's lede, the ranked
headlines, and the source count) and the **full report in that message's thread**,
so a channel other people are in gets one skimmable post a week and the discussion
stays attached to it. Link unfurling is off: a report cites twenty-plus sources,
and expanding them would bury the text and render untrusted web-search content
into the channel. The report also lands in the run's LangSmith trace. See
[Deploy your own](#deploy-your-own) to set it up.

---

## Loop 4 — the improvement loop

Using what happens in real runs to make the system better over time.

- **Evals** — a frozen-week golden dataset with planted defects, scored by
  **reference-free evaluators** (citation integrity, source quality, press
  releases cited by URL path, source recency, groundedness, dedup, editorial
  voice). Because they read only the report, the same evaluators grade the golden
  set offline *and* live traces online. Three model-based scorers (derived
  figures, contradictions, headings) run the logic check one kind at a time.
- **CI gate** — a GitHub Actions workflow runs the golden set through those
  evaluators on every push and PR, offline (no LangSmith, no secrets). It fails the
  build if an evaluator stops catching its planted defect or starts firing on the
  clean report — so a change that quietly weakens the evals can't merge. Lint
  (ruff) and a `langgraph validate` job run alongside it. `main` is protected and
  changes land by PR with **auto-merge on green**, so the gate — not a human —
  decides what reaches the deployment. A second workflow records each merge as
  an experiment on the `throughline-golden` dataset in LangSmith, so the gate's
  scores are visible there too.
- **Tracing** — every run is traced end to end in LangSmith.
- **Self-scoring runs** — a run that finishes is not a run that worked. Nobody
  watches the weekly run, and by the time anyone looks the report has already
  gone out, so each run scores itself and writes the scores to its own trace as
  feedback. Two families: the five report-quality scorers above, and **run
  health** — whether a report was produced at all, whether sources were actually
  archived, how many searches or delegations failed, what the verifier flagged,
  and whether delivery landed. Because report quality reuses the same scorers as
  the golden set, a production regression and a CI regression are directly
  comparable. Scoring is best-effort: it never breaks a run.
- **Alerting** — scores on a trace are passive. Three scheduled runs hit the
  search provider's plan usage limit, kept retrying (72, 63, and 39 failed
  searches), produced no report, and still finished "successfully". Now the first
  refusal of the plan or key stops search for the rest of the run, and a run
  whose key signals fail (no report, search refused, nothing archived, broken
  citations, delivery failed) posts a short alert to the report's Slack channel
  saying what happened.
- **Trend alerts** — a slow slide passes every single run. A fourth graph,
  `trends`, runs on Monday at 12:00 UTC, after the costs are filled in. It reads
  the dashboard's `data/index.json` and posts one Slack message when a score has
  been worse than usual for the last three reports: source quality, claims backed
  by a second source, groundedness, citation integrity, source recency, voice,
  cost, or run time. "Usual" is the median of up to eight reports before those
  three. All three must be worse, and their average worse by at least 0.1 (a
  quarter for cost and run time), so one bad week or a small wobble does not
  alert. It reads only, posts nothing when the scores are steady, and stops when
  the kill switch is on. Replayed over the weeks so far, it alerts once, from
  2 Nov to 16 Nov, when source quality fell from 0.58 to 0.18.

**Next in this loop:** reuse via **assistants** (so
others can spin up their own Throughline — their topics, sources, models,
cadence — against the same deployment without forking); and a forecasting /
self-evaluating prediction loop. See the [Roadmap](#roadmap).

---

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

The golden-eval gate (`tests/test_golden_evals.py`) asserts the clean report
passes every evaluator while each planted defect is caught by exactly its target
evaluator — no LangSmith, no API keys. The same suite runs in CI
(`.github/workflows/ci.yml`). The three logic defects need a model to catch
them, so offline the gate only checks that no deterministic scorer fires on
them; `THROUGHLINE_LIVE_EVALS=1 uv run pytest -k live` holds the logic scorers
to the full contract with real calls. The richer LangSmith-tracked experiment
(`uv run python -m evals.run_evals`, add `--with-judge` for the model scorers)
records the same scores on the `throughline-golden` dataset in LangSmith. CI
runs it too (`.github/workflows/golden-experiment.yml`): on every merge to main
it syncs the dataset from `evals/golden.py` and records an experiment, and on a
pull request that changes `evals/` it scores main's dataset with the branch's
evaluators. Each experiment carries its commit and branch in its metadata. The
job only records; the offline gate above decides what merges.

The rest of the suite covers the parts that only fail in production: search
resilience, the verbatim source archive, the typed subagent contracts, Slack
delivery, and the run-health signals. Everything runs offline in under a second.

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

## Deploy your own

The deployable graph is `throughline.agent:agent`, declared in
[`langgraph.json`](langgraph.json).

**Validate the config** (no account needed):

```bash
uv sync --group deploy
uv run langgraph validate      # checks langgraph.json + that the graph imports
uv run langgraph dev           # optional: serve the same graph locally
```

**Deploy** — two routes:

- **From the CLI** (quick bring-up): `uv run langgraph deploy` builds and ships the
  image to LangSmith Deployment (auth with `LANGSMITH_API_KEY`; builds remotely if
  you have no local Docker).
- **From GitHub** (continuous deployment): connect the repo in LangSmith so it
  auto-deploys on push to `main`. This links to the [CI gate](#loop-4--the-improvement-loop)
  — a change only reaches the deployment after the gate passes. For the gate to
  actually *block* a bad change, protect `main` (require the CI checks) so changes
  land via PR.

Set `ANTHROPIC_API_KEY` and `TAVILY_API_KEY` as deployment secrets.

**Model access — direct or via the LLM Gateway.** By default the agent calls
Anthropic directly with `ANTHROPIC_API_KEY`. Alternatively, route model calls
through the [LangSmith LLM Gateway](https://docs.langchain.com/langsmith/llm-gateway)
— one LangSmith key powers tracing *and* the models, no separate provider key:

```
ANTHROPIC_BASE_URL=https://gateway.smith.langchain.com/anthropic
ANTHROPIC_API_KEY=<your LangSmith key>   # on Deployment, LANGSMITH_API_KEY is injected automatically
```

Which models are used is **code config**, not env — edit `WORKER_MODEL` /
`EDITOR_MODEL` in [models.py](src/throughline/models.py). `TAVILY_API_KEY` still
needs a real Tavily key — web search isn't gatewayed.

**Publish to a dashboard** (optional). With these two set, each finished run adds
its report, topics, and scores to the repo's `site` branch, which GitHub Pages
serves as a read-only dashboard: the reports week by week, and the run's own
scores, cost, and run time over time. Nothing on the page can start a run. The
one thing a visitor can send is a rating of a week (useful or not, plus an
optional note), which goes to that week's LangSmith trace as `reader_rating` and
`reader_comment` feedback, next to the automatic scores. The run mints the two
feedback links on its own trace when it publishes; they need no key and can only
add those two kinds of feedback to that one trace. A run whose alert fired is
recorded as held, with the reason and no report, so a doubtful week is never
published unreviewed.

```
SITE_GITHUB_TOKEN=github_pat_...   # fine-grained, Contents read/write on this repo only
SITE_REPO=owner/throughline
# SITE_URL=https://news.example.com/   # only if the dashboard is not at owner.github.io/repo
```

A run publishes before its own trace has ended, so its cost and run time come
later. The [fill-costs](.github/workflows/fill-costs.yml) workflow adds them at
07:00 and 11:00 UTC on Mondays, from the finished trace. It needs a
`LANGSMITH_API_KEY` repository secret. Any week it misses is filled by the next
run.

Notes readers leave on the dashboard reach the editor only after review. On
Fridays the [reader-notes](.github/workflows/reader-notes.yml) workflow writes the
new ones into [reader_notes.md](reader_notes.md) on the `reader-notes/inbox`
branch and opens an issue. Keep, reword, or delete them and merge; the editor
reads the merged notes at the end of its prompt from the next run (at most 20,
300 characters each). With no notes the prompt is unchanged.

Throughline's standing goal is in [goal.md](goal.md), under its `## Goal`
heading. The editor, the heartbeat check, and the ask agent all read it, so the
weekly report, the mid-week note, and answers in Slack work toward the same
thing. The agent never writes it: edit it and merge, and the next run reads the
new version (at most 1,200 characters). The heartbeat's rules still decide what
counts as a change; the goal says why a note is worth sending.

**Deliver to Slack** (optional). Add these as deployment secrets and each finished
run posts a summary to the channel with the full report in its thread, and
a plain-text teaser (title, first sentence, headlines, dashboard link) as the
thread's last reply, ready to paste into a post:

```
SLACK_BOT_TOKEN=xoxb-...
SLACK_CHANNEL_ID=C0XXXXXXXXX
```

That needs a Slack app with the `chat:write` scope, installed to the workspace,
and the bot invited to the channel (`/invite @YourApp`). The channel ID is in the
channel's URL, or under **View channel details**.

An incoming webhook still works as a fallback and is used when no bot token is
set, but it posts the whole report as one message and cannot thread:

```
SLACK_WEBHOOK_URL=https://hooks.slack.com/services/XXX/YYY/ZZZ
```

**Take questions in Slack** (optional, needs the bot token above). Anyone in the
channel can mention the bot with a question and get a short sourced answer in
the thread. Set it up in this order, so Slack's check of the address passes:

1. Add the app's **Signing Secret** (Basic Information) as the deployment secret
   `SLACK_SIGNING_SECRET`. Without it the route refuses every request.
2. Add the bot scope `app_mentions:read` and reinstall the app.
3. Under **Event Subscriptions**, turn events on, set the Request URL to
   `https://<your-deployment>.us.langgraph.app/slack/events`, and subscribe to the
   bot event `app_mention`.

**Rate posts with a reaction** (same app and route). A 👍 on the weekly post (its
summary or any reply in its thread) or on a mid-week note writes `reader_rating`
1 on that run's trace, and a 👎 writes 0. Changing the reaction changes the
rating, and removing it removes the rating. Each reader has one rating per run.
Throughline saves the Slack timestamp of every message it posts with the run's
trace (Store namespace `("throughline", "slack_posts")`), so alerts and older
posts are not rated. To turn it on, add the bot scope `reactions:read`, subscribe
to the bot events `reaction_added` and `reaction_removed`, and reinstall the app.

**Schedule the weekly run** (once the deployment is live):

```bash
export LANGGRAPH_DEPLOYMENT_URL="https://<your-deployment>.us.langgraph.app"
export LANGSMITH_API_KEY="..."
uv run python scripts/create_cron.py            # weekly, Mon 05:00 UTC
uv run python scripts/create_cron.py --weekday-scan   # Tue to Sat 06:00 UTC, search only
uv run python scripts/create_cron.py --dream          # Sat 08:00 UTC, memory upkeep
uv run python scripts/create_cron.py --trends         # Mon 12:00 UTC, trend alerts
```

**Pause it (the kill switch).** A flag in the deployment's Store, checked before
the run does anything else. While it is on, each scheduled run ends at once: no
search, no model call, no report, nothing published, and no change to memory or
site ratings. It posts one line to Slack, "Throughline is paused, no report this
week." The weekday scan stops too. The crons and the deployment stay as they are,
so turning it off is all it takes to resume.

From GitHub: Actions, "Kill switch", Run workflow, then pick `on`, `off`, or
`status`. It needs two repository secrets, `THROUGHLINE_DEPLOYMENT_URL` and
`THROUGHLINE_DEPLOYMENT_KEY` (a LangSmith service key for the deployment's workspace;
the Viewer role is enough).
From a terminal, with the same two values exported as above:

```bash
uv run python scripts/kill_switch.py status
uv run python scripts/kill_switch.py on --reason "Away over Christmas"
uv run python scripts/kill_switch.py off
```

If the flag cannot be read, the run goes ahead and logs why. Two stops do not
depend on the Store: delete the cron (`create_cron.py` recreates it), or revoke
the Gateway key the deployment uses for model calls, after which every model
call fails at once.

### Spend cap

The deployment's `LANGSMITH_API_KEY_GATEWAY` secret is the `throughline-gateway`
service key (Governance Demos org, Demo workspace, Gateway Invoker role, no
expiry), also kept in `~/.config/langsmith/env` as `THROUGHLINE_GATEWAY_KEY`.
The Gateway policy `throughline-spend-cap`, scoped to that key only, blocks calls
over $15 a day or $60 a month. A blocked call returns 402, and the run ends with
a Slack alert naming the policy. To change a limit, edit the policy's rules in
LLM Gateway, Policies. A policy's scope cannot be edited, so a new or rotated key
needs a new policy.

## Deploy on LangSmith Managed Agents (beta)

A second route, in [`managed/`](managed/): the same agent on
[LangSmith Managed Agents](https://docs.langchain.com/langsmith/python/managed-agents-deploy),
which runs it as a managed Deep Agent with its own schedule and memory. It is
built from the package's own parts (prompt, subagents, middleware, the end-of-run
step that delivers, scores, and publishes), so the two routes run the same
agent. The route above stays the default; this one needs a LangSmith workspace
with Managed Agents.

```bash
cd managed
cp .env.example .env      # model and search keys, plus the optional Slack and dashboard ones
uv sync
uv run mda dev            # run it locally, with Studio
uv run mda deploy         # deploy it, with the weekly schedule in schedules/weekly.py
```

Differences from the route above:

- Cross-week memory lives under `/memories/agent/`, the only folder Managed Agents
  keeps between runs (declared in `memory.py`; `agent.py` sets
  `THROUGHLINE_MEMORY_PREFIX`). To carry over an existing ledger, put
  `coverage.md` in a folder and run `uv run mda memory upload <folder>`.
- The schedule is `schedules/weekly.py` (Mondays 05:00 UTC), not a cron created
  with a script. Schedules need `identity.py`, which admits LangSmith API keys.
- `mda deploy` sends `managed/.env` to the deployment; it does not build from
  GitHub on each push.
- `managed-deepagents` is pinned exactly because the product is in beta.

## Self-host on your own infra

Nothing here is locked to the managed platform. There are three ways to run it,
with increasing infrastructure, and Redis/Postgres are a property of the serving
layer, not of the agent:

**1. Just the agent (free, no LangSmith).** The graph is standard LangGraph
(`langgraph` / `langchain` / `deepagents`), so it is plain Python.
`uv run python -m throughline.run` runs the whole thing end to end with **no Redis,
no Postgres, and no LangSmith** — just the deps and your API keys (Anthropic +
Tavily), persisting memory to local files. If you want the serving layer (an API,
a queue, scheduling, a shared store) without any licence, you bring your own: wrap
this graph in your own server/scheduler/storage. The agent and its logic are fully
open; only *our* managed server is licensed.

**2. Self-hosted server.** For the full serving layer as a package, run the
committed `Dockerfile` + `docker-compose.yml` (generated with
`uv run langgraph dockerfile Dockerfile --add-docker-compose`). The compose stack
is the LangGraph Agent Server plus the two services it needs: Postgres (the store)
and Redis (the queue).

```bash
cp .env.example .env      # add ANTHROPIC_API_KEY / TAVILY_API_KEY (+ SLACK_WEBHOOK_URL)
docker compose up         # agent server on http://localhost:8123
```

This runs on your infra, but note the Agent Server is the commercial piece: it
requires a `LANGSMITH_API_KEY` and a `LANGGRAPH_CLOUD_LICENSE_KEY` (verified at
startup, with a licence check to `beacon.langchain.com`), and you own the stack
(scaling, backups, uptime). So this route is your infrastructure, not a
LangSmith-free one. For a genuinely licence-free run, use option 1.

**3. Managed.** Let [LangSmith Deployments](#deploy-your-own) run that same server
for you. Same graph, none of the operational burden.

Pick the point on that line that fits how much infrastructure you want to own.

## Roadmap

Building in public — grouped by the loop each item belongs to. **Every loop has
open items**: none is "finished", each can be pushed further. Rough order within
each; contributions and ideas welcome.

### Loop 1 · Agent

_Done:_

- [x] Cross-week memory & continuity
- [x] Track storylines week-over-week (what changed, what's new)
- [x] Topic-level cross-week dedup
- [x] Config-driven source allow/deny lists & scan seeds (`sources.toml`)
- [x] Non-sources dropped from search results — social posts, profiles, and the
  search provider's own pages (27% of results in the five weeks to 14 Dec) never
  reach a researcher. Sending them to the search as excluded domains was tested
  and left out: the provider does not fill the freed slots, so usable results
  fell from 121 to 92 over 22 searches
- [x] Scan seeds phrased as news ("AI regulation news" rather than "AI policy
  regulation"). The old topic phrases returned glossaries and company pages:
  about half the scan was news from that week, against 90-95% with the new
  seeds, at the same scan size
- [x] Topic count in `sources.toml` (`min_topics`, `max_topics`, 4 and 6 by
  default), next to the scan seeds, so it can be changed without editing the prompt
- [x] Topic selection checked over nine published weeks (20 Oct to 14 Dec): of
  35 stories that two or more outlets covered in the scan, 24 were kept, 5 had
  been covered in earlier weeks, and the week's top story was kept in 7 of 9
  weeks. The misses traced to the scan (fixed by the news-phrased seeds) and to
  the old file-by-file citation check (replaced), not to the editor's choice

### Loop 2 · Verification

_Done:_

- [x] Citation verification + bounded re-research loop
- [x] Cheaper citation checking — the checker gets a topic's whole source archive
  in one message and grades every claim in one model call, instead of reading
  and grepping file by file. On the largest recorded topic (31 files) that went
  from 48 calls and $0.83 to one call and $0.10. Archives too big to send at once
  are read file by file as before
- [x] Human-in-the-loop review on risk signals
- [x] Deterministic in-graph citation numbering
- [x] Final-pass reviewer over the whole report
- [x] Verbatim source capture in code — the archive the verifier reads is the
  search tool's own output, not the researcher's paraphrase of it
- [x] Structured, typed subagent outputs — researcher, verifier, and reviewer
  return validated JSON, so a verdict cannot be a mis-parsed line of prose
- [x] Corroboration per claim — a claim reaches the report only with a primary
  source or two independent ones; single-source claims are left out with no
  extra research
- [x] Learned site ratings — each new site is rated once and the rating kept
  across weeks, so two weak sites cannot corroborate each other; `sources.toml`
  overrides
- [x] Source-level dedup checked and not needed — one source repeated across 13
  published weeks, and that came from a rerun of the same week. Topic-level dedup
  already stops a story being covered twice
- [x] Source quality scored by the learned site ratings — the share of cited
  sites that are not weak (aggregator, social, marketing), naming the weak ones.
  It was the share on the short allow list, which scored 0.09 to 0.28 on runs
  where 88-95% of cited sites were news, analysis, official, or listed

_Next:_

- [ ] Site ratings as reviewed knowledge. A changed rating is proposed as a pull
  request on `sources.toml` for a person to approve, instead of being written
  straight to the Store

### Loop 3 · Event

_Done:_

- [x] Deployment (LangGraph Platform)
- [x] Persistent-memory Store swap
- [x] Headless in-graph output
- [x] Scheduled weekly cron
- [x] Weekday scan. A search-only run Tuesday to Saturday saves the past day's
  stories, and the Monday scan mixes them in at its usual size, so the week is
  not one snapshot
- [x] Heartbeat. The weekday run also checks the latest report's storylines,
  posts a mid-week note only when one moves, and keeps a watch list on the
  dashboard
- [x] Memory upkeep. A Saturday pass keeps the coverage ledger to six recent weeks
  plus one line per older storyline, with a backup and checks before it writes
- [x] Slack delivery
- [x] Slack summary (lede + ranked headlines) with the full report in-thread
- [x] Resilience — search transport retries (incl. 429/5xx), searches that fail
  return an error instead of raising, and a failed subagent is retried once then
  dropped rather than killing the run
- [x] Reproducible deploys — dependencies pinned to the minor CI tests, since the
  platform builds from `pyproject.toml` and not the lockfile
- [x] Public [dashboard](https://joel-langchain.github.io/throughline/). Each run
  publishes its report, scores, and cost to a read-only page. A week whose alert
  fired is recorded with the reason and no report
- [x] Lede + ranked headlines beside the full report — the dashboard shows each
  week's lede with a numbered "In this report" list that jumps to each section,
  so `report.md` itself does not repeat it
- [x] Cost controls — a model call budget per subagent task, which ends the tool
  loops that drove the expensive runs, and an alert when a run costs more than
  $15
- [x] Social teaser — a plain-text post built in code from the report's title,
  first sentence, and headlines, with a link to the dashboard. It is the last
  reply in the Slack thread and is saved with the week's run data. No model call

_Next:_

- [ ] Run on LangSmith Managed Agents. Port the editor and subagents to the
  managed agent format (instructions, skills, schedule, Slack channel) and run it
  beside the current deployment before switching
- [ ] Email digest
- [ ] LinkedIn posting via MCP (draft → review → post)
- [ ] Dashboard on a custom domain, so its address stays the same if the repo moves

### Loop 4 · Improvement

_Done:_

- [x] Golden-set evals + reference-free evaluators
- [x] Automated tests + CI gate (blocks regressions; auto-merge on green)
- [x] End-to-end tracing
- [x] Online evaluators — every production run scores itself onto its trace,
  report quality plus run health
- [x] Alerting — a run that needs a person posts a Slack alert, and a refused
  search plan or key stops search for the rest of the run
- [x] Cost by stage. Each run's model cost is split across citation checking,
  editing, research, and final review from its trace, and charted week by week
- [x] Recency and press-release checks. Each run scores the share of sources
  dated inside the week it covers, and whether any cited URL is a press release
  by its path (a release hosted on a newspaper's site, which the domain list
  cannot see). Groundedness also checks attributed quotes, and no longer splits
  sentences after "vs." or "H.R."
- [x] Reader feedback. Readers rate each week on the dashboard (useful or not)
  and can add a note on what was wrong or missing. Both land on that week's
  trace beside the automatic scores, through feedback links the run mints when it
  publishes. Weeks from 21 Dec on
- [x] Trend alerts. A Monday check posts when a score has been worse than usual
  for three reports in a row (source quality falling, cost rising), not only
  when a single run fails

_Next:_

- [ ] LangSmith Engine on the weekly traces. Engine looks for repeated failures
  across runs and proposes fixes, which must pass the golden set before they merge
- [ ] Reuse via assistants — others configure their own Throughline (topics,
  sources, models, cadence) against the same deployment
- [ ] Forecasting. Record predictions each week, score them against what happens,
  and chart how often they came true on the dashboard
- [ ] Market-movement analysis — where things are heading, not just what happened
- [ ] Chat with the week — Q&A over the report and its research archives

### Persistent agent

Throughline runs once a week from a schedule. A persistent agent works toward a
goal over days, wakes up on its own, and gets better the longer it runs. These
items close that gap, grouped by the 12 concepts in
[Building Persistent Agents](https://www.langchain.com/blog/building-persistent-agents).
The Monday report stays the main output, and none of these may make the Monday
run longer.

_Already in place:_

- [x] 02 Memory. A coverage ledger across weeks, and site ratings kept in the Store
- [x] 04 Triggers. The weekly cron, the weekday scan, and asks from Slack:
  mention Throughline in its channel with a question and it searches recent news
  and answers in the thread with numbered sources, saying when the report last
  covered the story. A signed `/slack/events` route starts a short `ask` run (at
  most 8 model calls, 5 asks a day, none while paused); it writes nothing to
  memory or the dashboard
- [x] 06 Durable runs. It runs on LangGraph Platform, which saves each step
- [x] 07 Traces and 08 Evals. End-to-end tracing, the golden set in CI, and every
  production run scored onto its trace
- [x] 03 Human feedback. Reader notes from the dashboard, once reviewed, become
  notes the editor reads before the next report, so a correction changes how it
  writes, not just that week's score
- [x] 11 Limits. A model call budget per subagent task, an alert over $15, and a
  hard cap outside the agent: the deployment calls models with its own LLM
  Gateway key, and a spend policy on that key blocks calls over $15 a day or $60
  a month. A blocked call ends the run with a Slack alert naming the policy,
  instead of a silent failure
- [x] 12 Kill switch. A pause flag the run checks before anything else, set from
  a GitHub workflow or a script, with a test that a paused run makes no model
  call and publishes nothing. Deleting the cron and revoking the Gateway key are
  documented as the stops that do not depend on it
- [x] 02 Memory upkeep (dreaming). A Saturday pass tidies the coverage ledger. It
  folds weeks older than six into one line per storyline, keeps the later fact
  where lines disagree, and marks storylines that have ended. Every older line
  must land in exactly one storyline, and the old ledger is backed up first
- [x] 02 Memory upkeep, part 2. The Saturday tidy also writes a short Run checks
  section into memory: for the last four reports, what the logic check flagged by
  kind, the claims the verifier could not support, subagents stopped by their call
  budget, and reader ratings, plus any problem seen in two or more reports. It is
  built in code from the dashboard index, the traces, and the ratings, with no
  model call and no reader comments. The editor reads it first and avoids
  repeating those problems
- [x] 05 Heartbeat. The weekday scan checks the latest report's storylines, can
  set its own date to check back (such as after a vote or a launch), and posts a
  short mid-week note only when a storyline moves. The watch list and its notes
  show on the dashboard as "What we're watching"
- [x] 01 Goal. A standing goal in place of a weekly task: keep the reader current
  on the AI storylines that matter. It lives in `goal.md`, changes only by pull
  request, and the editor, the heartbeat, and asks all read it, so the weekly
  report is one output of the goal. Reader ratings measure it: 👍 and 👎
  reactions on the Slack posts, since the dashboard links went unused for
  eighteen weeks
- [x] 10 Identity, part 1. `throughline-prod` is in the Agent Registry with an
  owner and its four environments. Scheduled runs trace to Production
  (`throughline-prod-production`) and local runs to Local
  (`throughline-prod-local`), so test runs no longer sit in a separate project

_Next:_

- [ ] 01 Goal, part 2. An Engine goal on the reader ratings, so Engine looks for
  changes that raise them. Waiting on Engine (see 09)
- [ ] 10 Identity, part 2. Move the Slack and GitHub tokens out of environment
  variables into LangSmith, where they are added to requests on the way out (Tool
  Gateway). Waiting on Tool Gateway: it proxies MCP servers only, so this would
  mean posting to Slack as a person instead of the bot and publishing through
  GitHub's MCP tools. The Slack signing secret for asks stays a secret either way
- [ ] 09 Improvements is the Engine item in Loop 4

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
