# Deploying Throughline

Running Throughline on a schedule: on LangSmith Deployments, on LangSmith
Managed Agents, or on your own infrastructure. To run it once on your machine,
see the [README](../README.md#run-locally).

## Deploy your own

The deployable graph is `throughline.agent:agent`, declared in
[`langgraph.json`](../langgraph.json).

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
  auto-deploys on push to `main`. This links to the [CI gate](design.md#loop-4--the-improvement-loop)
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
`EDITOR_MODEL` in [models.py](../src/throughline/models.py). `TAVILY_API_KEY` still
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
later. The [fill-costs](../.github/workflows/fill-costs.yml) workflow adds them at
07:00 and 11:00 UTC on Mondays, from the finished trace. It needs a
`LANGSMITH_API_KEY` repository secret. Any week it misses is filled by the next
run.

Notes readers leave on the dashboard reach the editor only after review. On
Fridays the [reader-notes](../.github/workflows/reader-notes.yml) workflow writes the
new ones into [reader_notes.md](../reader_notes.md) on the `reader-notes/inbox`
branch and opens an issue. Keep, reword, or delete them and merge; the editor
reads the merged notes at the end of its prompt from the next run (at most 20,
300 characters each). With no notes the prompt is unchanged.

Throughline's standing goal is in [goal.md](../goal.md), under its `## Goal`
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

A second route, in [`managed/`](../managed/): the same agent on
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
