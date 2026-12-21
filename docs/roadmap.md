# Roadmap

Building in public. Every item, done and open, is grouped by the loop it belongs
to, in rough order. Ticked items stay here as the record of progress, and the
[README](../README.md#roadmap) lists only what is open. No loop is finished;
each can be pushed further. Contributions and ideas are welcome.

## Loop 1 · Agent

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

## Loop 2 · Verification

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

## Loop 3 · Event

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

## Loop 4 · Improvement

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

## Persistent agent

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
