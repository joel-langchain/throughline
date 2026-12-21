# How Throughline works

The design in full: the four loops, what each part does, and why. The
[README](../README.md) has the short version.

## Built as four loops

Throughline is built as **four nested loops of agent engineering**, each one
wrapping the last (framing from LangChain's
[Art of Loop Engineering](https://www.langchain.com/blog/the-art-of-loop-engineering)).
It's worth designing for all four from the start, even the ones you build later.
Across all four it is also becoming a persistent agent: see
[Persistent agent](#persistent-agent) at the end.

| Loop | What it does | Status |
| --- | --- | --- |
| **1 · Agent loop** | Editor clusters the week into topics; parallel researchers gather sources; synthesise one cited report | ✅ built |
| **2 · Verification loop** | Verifier checks claims against their sources, re-researches gaps, drops what can't be backed; deterministic citation numbering | ✅ built |
| **3 · Event loop** | Deployed on LangGraph Platform; a weekly cron runs it unattended, a weekday scan and heartbeat follow its storylines, readers can ask it questions in Slack, and each report goes to Slack and a public dashboard | ✅ live |
| **4 · Improvement loop** | Golden-set evals gate every change in CI; every production run scores itself on quality and health, posts a Slack alert when it needs a person, and is rated by readers; reuse via assistants next | 🛠 building |

---

## Loop 1 — the agent loop

The editor (a strong model) clusters the week's writing into the topics that
emerge from the data (between 4 and 6 by default, set in `sources.toml` with the
scan seeds, which are phrased as news searches such as "AI regulation news"), then delegates each to its own researcher **in parallel**,
each in an **isolated context**. Bulky raw search text is quarantined in each
researcher's scratch folder so it never floods the editor's context. The archive
is written **by the host, not the model**: a middleware captures each search
result exactly as the tool returned it, so the evidence the verifier checks is
what the researcher actually saw rather than its retelling of it.

```mermaid
flowchart TD
    GOAL[(Standing goal<br/>goal.md)] --> B
    MEM[(Cross-week memory<br/>coverage ledger,<br/>run checks, reader notes)] --> B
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
    HR --> LC{Logic check<br/>figures, contradictions,<br/>headings}
    HITL -->|no| LC
    FP -->|revise| S
    LC -->|finding| S
    FP -->|approve| RN[Renumber citations in-graph<br/>to a global 1..N sequence]
    FP -->|approve| U[(Update memory<br/>for next week)]
    RN --> D[Deliver: report.md, dated archive,<br/>Slack post + teaser, dashboard]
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

### The standing goal

Throughline works toward one goal rather than a weekly task: keep the reader
current on the AI storylines that matter. The goal is in [goal.md](../goal.md),
under its `## Goal` heading, and says what "matters" and "current" mean. The
editor reads it before the source rules, the heartbeat check reads it before
its rules for what counts as a change, and the ask agent reads it before its
memory, so the weekly report, the mid-week note, and answers in Slack aim at
the same thing. The agent never writes it: it changes only by pull request, and
it is capped at 1,200 characters so it cannot make the run noticeably longer.
Reader ratings measure it (Loop 4). With no file, the prompts are unchanged.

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

Two more things reach the editor before it starts, so what went wrong before
changes how it writes, not only that week's score:

- **Run checks.** The same tidy pass writes a short "Run checks" section into the
  ledger: for each of the last four reports, what the logic check flagged by
  kind, the claims the verifier could not support, the subagents stopped by
  their call budget, and how readers rated it, plus any problem seen in two or
  more reports. It is built in code from the dashboard index, the traces, and
  the ratings, with no model call (`run_checks.py`). The editor reads it first
  and avoids repeating those problems.
- **Reader notes.** Notes readers leave on the dashboard are public input, so
  none reaches the editor unreviewed. A Friday job proposes new ones in
  [reader_notes.md](../reader_notes.md) on a branch and opens an issue; the
  maintainer keeps, rewords, or deletes them and merges. The merged notes go at
  the end of the editor's prompt (at most 20, of up to 300 characters each).

---

## Loop 2 — the verification loop

Once researchers report back, the editor drops the `SKIP`s (the quality gate),
then each kept topic is checked before it can reach the report:

- **Citation verification** — a verifier subagent checks each kept topic's claims
  against its quarantined sources. It gets the topic's whole archive in one
  message and grades every claim in one model call; on the largest recorded topic
  (31 files) that took one call and $0.10, against 48 calls and $0.83 reading file
  by file. An archive too big to send at once is still read file by file. On a `FLAG`, it re-dispatches the researcher to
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
into the channel. The thread's last reply is a plain-text teaser (title, first
sentence, headlines, and a dashboard link), built in code with no model call,
ready to paste into a post. Each message's Slack timestamp is saved in the Store
with its run, so a reader's reaction can be traced back to that run (Loop 4).
The report also lands in the run's LangSmith trace.

**The dashboard.** Each finished run also publishes to a public, read-only
[dashboard](https://joel-langchain.github.io/throughline/), a static site on the
repo's `site` branch. The run writes the week's report, teaser, topics, scores,
and rating links, and adds one line to the week index. Nothing on the page can
start a run. A run whose alert fired is recorded as held, with the reason and no
report, so a doubtful week never goes public unreviewed and a lost week shows as
lost. Cost, cost by stage, and run time are only known once the trace has ended,
so a scheduled job fills them in a few hours after the Monday run. See
[Deploy your own](deploy.md#deploy-your-own) to set up Slack and the dashboard.

**Asks from Slack.** Mentioning Throughline in its channel with a question
("what is the latest on the EU AI Act delay?") starts a short research run, and
the answer comes back in the same thread. Slack posts the mention to a custom
`/slack/events` route on the deployment. The platform does not check its own
API key on custom routes, so the route checks Slack's request signature and
refuses anything unsigned, wrongly signed, or more than five minutes old; it
answers Slack at once and runs the `ask` graph in the background, and Slack's
retries are dropped so one mention is one run. One agent (the editor's model)
searches recent news with the researchers' domain rules and answers in at most
150 words with numbered sources. It sees the ledger's storylines and latest
weeks, so it can say when the report last covered the story. Limits: at most 8
model calls per ask, 5 asks a day, only from the report's channel, and none while
the kill switch is on. An ask reads memory but writes nothing to it, the report,
or the dashboard. The same route takes reader reactions (Loop 4).

**The kill switch.** One flag in the deployment's Store, read before a run does
anything else. While it is on, every scheduled graph ends at once: no search, no
model call, no report, nothing published, and no change to memory or site
ratings. The weekly run posts one line to Slack so a quiet Monday is explained.
It is set from a GitHub workflow or `scripts/kill_switch.py`, and a test checks
that a paused run makes no model call and publishes nothing. If the flag cannot
be read the run goes ahead and logs it, since a Store fault should not cost a
week. Deleting the cron and revoking the run's Gateway key are the stops that do
not depend on the Store.

**A spend cap outside the agent.** The call budget and the $15 alert (Loop 2)
live inside the agent, so they cannot stop a bug in the agent itself. The
deployment therefore calls models through the LangSmith LLM Gateway with its own
key, and a spend policy on that key blocks calls over $15 a day or $60 a month.
A blocked call returns an error naming the policy; a middleware turns it into an
ended agent and a Slack alert that names the policy, instead of a failed run. See
[Spend cap](deploy.md#spend-cap).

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
- **Tracing** — every run is traced end to end in LangSmith. `throughline-prod`
  is in the Agent Registry with an owner and four environments: scheduled runs
  trace to Production (`throughline-prod-production`) and local runs to Local
  (`throughline-prod-local`).
- **Self-scoring runs** — a run that finishes is not a run that worked. Nobody
  watches the weekly run, and by the time anyone looks the report has already
  gone out, so each run scores itself and writes the scores to its own trace as
  feedback. Two families: the seven report-quality scorers above, and **run
  health** — whether a report was produced at all, whether sources were actually
  archived, how many searches or delegations failed, what the verifier flagged,
  and whether delivery landed. Because report quality reuses the same scorers as
  the golden set, a production regression and a CI regression are directly
  comparable. Scoring is best-effort: it never breaks a run.
- **Cost by stage** — each run's model cost is split from its trace across
  citation checking, editing, research, and final review, and charted week by
  week on the dashboard, so a change in cost points at the stage that caused it.
- **Reader ratings** — the automatic scores say whether a report is sound, not
  whether it was useful. Readers rate it in two places, and both land on the
  run's trace as `reader_rating` (1 useful, 0 not) beside the automatic scores. On
  the dashboard, each week has rating and note links the run mints on its own
  trace. In Slack, a 👍 or 👎 on the weekly post, any reply in its thread, or a
  mid-week note rates that post's run, found through the timestamp saved when it
  was posted; removing the reaction removes the rating. One rating per reader per
  run, keyed on a short hash of the reader's Slack id, not the id itself. The
  dashboard links went unused for eighteen weeks, which is why reactions were
  added. Ratings feed the run checks the editor reads (Loop 1) and measure the
  standing goal.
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

### Running the evals and tests

```bash
uv run pytest        # offline golden-eval gate + delivery/config/graph tests
uv run ruff check .  # lint
```

The golden-eval gate (`tests/test_golden_evals.py`) asserts the clean report
passes every evaluator while each planted defect is caught by exactly its target
evaluator — no LangSmith, no API keys. The same suite runs in CI
([ci.yml](../.github/workflows/ci.yml)). The three logic defects need a model to catch
them, so offline the gate only checks that no deterministic scorer fires on
them; `THROUGHLINE_LIVE_EVALS=1 uv run pytest -k live` holds the logic scorers
to the full contract with real calls. The richer LangSmith-tracked experiment
(`uv run python -m evals.run_evals`, add `--with-judge` for the model scorers)
records the same scores on the `throughline-golden` dataset in LangSmith. CI
runs it too ([golden-experiment.yml](../.github/workflows/golden-experiment.yml)): on every merge to main
it syncs the dataset from `evals/golden.py` and records an experiment, and on a
pull request that changes `evals/` it scores main's dataset with the branch's
evaluators. Each experiment carries its commit and branch in its metadata. The
job only records; the offline gate above decides what merges.

The rest of the suite covers the parts that only fail in production: search
resilience, the verbatim source archive, the typed subagent contracts, Slack
delivery, and the run-health signals. Everything runs offline in a few seconds.

**Next in this loop:** reuse via **assistants** (so
others can spin up their own Throughline — their topics, sources, models,
cadence — against the same deployment without forking); and a forecasting /
self-evaluating prediction loop. See the [Roadmap](roadmap.md).

---

## Persistent agent

A weekly job runs when it is told to. A persistent agent works toward a goal over
days, wakes up on its own, and gets better the longer it runs. Throughline is
moving from the first toward the second, using the 12 concepts in
[Building Persistent Agents](https://www.langchain.com/blog/building-persistent-agents).
The pieces are described above where they belong:

- **Goal:** [the standing goal](#the-standing-goal), measured by reader ratings
- **Memory and its upkeep:** [cross-week memory](#cross-week-memory-the-agents-context),
  the Saturday tidy, and run checks
- **Triggers:** the weekly cron, the weekday scan and heartbeat, and asks from Slack
  ([Loop 3](#loop-3--the-event-loop))
- **Human feedback:** reviewed reader notes and reader ratings
- **Durable runs, traces, and evals:** LangGraph Platform, LangSmith tracing, the
  golden set in CI, and self-scoring runs ([Loop 4](#loop-4--the-improvement-loop))
- **Limits and the kill switch:** the call budget, the cost alert, the Gateway
  spend cap, and the pause flag
- **Identity:** the Agent Registry entry and its environments

One rule holds for all of them: none may make the Monday run longer. The
[roadmap](roadmap.md#persistent-agent) tracks which concepts are done and which
are open.
