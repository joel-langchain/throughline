"""The weekly AI-news agent.

Architecture (deepagents editor + subagent team):

    editor (strong model)
      │  read /memories/coverage.md → know what past weeks already covered
      │  scan_ai_week() once → cluster the week into topics
      │  tag each NEW vs DEVELOPING, drop pure repeats (cross-week dedup)
      │  delegate each kept topic in parallel via the task tool
      ├──► topic-researcher (cheap model, own tools + scoped disk)
      │       search reputable sources (raw hits are quarantined for it, in code,
      │       to /research/<topic>/sources/), return one cited summary
      │       + a press-release verdict
      └──► ... one researcher per topic ...
      collect summaries, drop the ones that fail the quality gate,
      then check each kept topic's citations against its quarantined sources
      via a citation-verifier subagent; on a FLAG, re-dispatch the researcher to
      close the gap and re-verify (bounded retry — loop 2), dropping/correcting
      any claims that still cannot be supported,
      synthesise ONE report with citations → /output/report.md, then
      have a final-pass-reviewer subagent read the assembled report end to end
      (APPROVE/REVISE on whole-report coherence) before publishing, then
      update memory (/memories/coverage.md + /memories/this-week.json) so
      next week builds on this one.

Two rules the system must hold to:
  1. Only reputable, independent sources (researchers/analysts, not vendor blogs).
  2. If a summary is just a reworded press release, it does not go out.

Cross-week memory lives under /memories/ (the deepagents convention). Today it is
persisted by the runner mirroring /memories/ to ./memory; on deployment that path
swaps to a persistent StoreBackend with no change to this agent.
"""

import dataclasses
import re
from datetime import date

from deepagents import FilesystemPermission, create_deep_agent
from deepagents.backends import CompositeBackend, StateBackend, StoreBackend
from langchain.agents.middleware import (
    AgentMiddleware,
    InterruptOnConfig,
    ToolRetryMiddleware,
    after_agent,
    before_agent,
    dynamic_prompt,
)
from langchain.agents.middleware.types import ToolCallRequest
from langchain_core.messages import HumanMessage, ToolMessage
from langgraph.types import Command

from throughline import budget, control, goal, logic_check, ratings, site_ratings
from throughline.citations import renumber as renumber_citations
from throughline.config import (
    MAX_TOPICS,
    MAX_VERIFY_RETRIES,
    MEMORY_PREFIX,
    MIN_SOURCES,
    MIN_TOPICS,
    PRESS_RELEASE_DOMAINS,
    SENSITIVE_TERMS,
    UNCERTAINTY_MARKERS,
)
from throughline.delivery import deliver_alert, deliver_report
from throughline.inline_archive import InlineArchiveMiddleware
from throughline.models import model, strong_model
from throughline.monitoring import _current_run_id as current_trace_id
from throughline.monitoring import alert_reason, alert_text
from throughline.monitoring import record as record_run_signals
from throughline.prepublish import findings_block, report_findings
from throughline.publish import publish_run
from throughline.quarantine import QuarantineSourcesMiddleware
from throughline.reader_notes import editor_section as reader_notes_section
from throughline.schemas import FinalPassResult, ResearchResult, VerificationResult
from throughline.tools import (
    internet_search,
    reset_search_outage,
    scan_ai_week,
    search_outage,
)

# --- Today's date, injected at run time ------------------------------------

# Defined before the subagent specs because every agent in the system gets it:
# the editor AND each subagent. A model does not know the wall-clock date on its
# own, and a researcher left to guess searched for "... solution 2024" in 2026.


def _system_text(system_message: object) -> str:
    """Coerce a system prompt (str, SystemMessage, or content blocks) to text."""
    if system_message is None:
        return ""
    if isinstance(system_message, str):
        return system_message
    content = getattr(system_message, "content", system_message)
    if isinstance(content, list):
        parts = [
            block if isinstance(block, str) else block.get("text", "")
            for block in content
            if isinstance(block, (str, dict))
        ]
        return "\n".join(p for p in parts if p)
    return str(content)


def append_todays_date(system_message: object, today: date | None = None) -> str:
    """Return the system prompt with today's date appended.

    The report title, the coverage ledger's week label, and this-week.json all key
    off *today's* date, and the researchers' search queries do too. Supplying it
    here — rather than only in the local runner's prompt — means a headless /
    scheduled run dates its report, memory, and searches correctly, and local and
    deployed runs get the date the exact same way.
    """
    day = today or date.today()
    return f"{_system_text(system_message)}\n\nFor this run, today's date is {day:%Y-%m-%d}."


@dynamic_prompt
def todays_date_middleware(request) -> str:
    return append_todays_date(request.system_message)


# Attached to every subagent spec below, so the researcher, verifier, and reviewer
# know the date as well as the editor does.
subagent_middleware = [todays_date_middleware, budget.gateway_block_middleware]


# --- The research subagent -------------------------------------------------

RESEARCHER_PROMPT = """You are an AI-news analyst researching ONE topic for a
weekly report. You will be given a single topic and an assigned research folder.

How to work:
1. Use internet_search a few times to find what actually happened on this topic
   this week: releases, results, primary papers, credible analysis. ALWAYS pass
   your assigned research folder as `research_folder`. If a search comes back
   with an `error` field and no results, the search itself failed — run it again
   or rephrase it. Do not read a failed search as "no coverage". The one
   exception: if the error says search is unavailable for the rest of this run,
   stop searching at once and return SKIP with that as the reason.
2. Your searches are archived for you. Every result is written verbatim to
   /research/<topic>/sources/ automatically, as the tool returned it. Do NOT
   copy search output into a file yourself, and do NOT use write_file for
   sources — it is already done, and a hand-written copy would only compete with
   the real archive.
3. Write your summary from what you found. Each claim must later be backed by a
   primary source (the paper, the filing, the organisation's own announcement
   of what it did) or by two independent sources, or it is left out. So where
   several of your results state the same claim, cite them all.

FOLLOW-UP REQUESTS (a gap-closing re-dispatch):
- If your task says specific claims were UNSUPPORTED in a previous pass, this is a
  second look. FIRST list /research/<topic>/sources/ and read what you already
  have, THEN run additional searches aimed squarely at those flagged claims. The
  new results are archived alongside the old ones, so nothing is lost and you
  need not rewrite anything.
- Return an updated summary that keeps ONLY claims your sources actually support;
  correct or drop the ones you could not substantiate. Do not restate a claim you
  still cannot back.

SOURCE QUALITY (rule 1 — hard requirement):
- Prefer independent, reputable sources: primary papers (arXiv), respected
  researchers and analysts, independent journalists.
- Each search result carries a `source_quality` field ("reputable" or
  "unverified") and known press-release/wire domains are already removed. Lean on
  the "reputable" ones; treat "unverified" results with more caution.
- Treat vendor/company blogs and press releases as claims, not facts. You may
  mention them, but do not present marketing as findings.

PRESS-RELEASE CHECK (rule 2 — hard requirement):
- If, after searching, the only substance you can find is a reworded press
  release or announcement with no independent reporting or analysis, do NOT
  fabricate significance. Say so.

YOUR REPLY:
Return the structured result you have been given a schema for: the topic, a
KEEP/SKIP verdict, a one-line reason, your summary, and the sources behind it.
The summary's [n] markers key to the sources list in order — [1] is the first
source you list, [2] the second. Cite the URL exactly as the search returned it.
Do not paste raw search dumps into your reply — those live in your archive."""

research_permissions = [
    FilesystemPermission(operations=["read", "write"], paths=["/research/**"], mode="allow"),
    FilesystemPermission(operations=["write"], paths=["/**"], mode="deny"),
]

topic_researcher = {
    "name": "topic-researcher",
    "description": (
        "Research ONE AI-news topic and return a short cited summary plus a "
        "KEEP/SKIP verdict. Delegate one topic per call."
    ),
    "system_prompt": RESEARCHER_PROMPT,
    "tools": [internet_search],
    "model": model,
    "permissions": research_permissions,
    # The quarantine middleware archives each search itself, so the evidence the
    # verifier checks against is the tool's own output rather than the
    # researcher's retelling of it.
    # The budget ends a search loop that has gone on far past a normal topic.
    "middleware": [
        *subagent_middleware,
        QuarantineSourcesMiddleware(),
        budget.TaskBudgetMiddleware("topic-researcher", budget.RESEARCHER_CLOSING),
    ],
    # The verdict gates whether a topic reaches the report, so it is a typed
    # field the model must fill, not a header the editor has to parse.
    "response_format": ResearchResult,
}


# --- The citation verifier subagent ----------------------------------------

VERIFIER_PROMPT = """You are a citation checker for a weekly AI-news report. You
are given ONE topic, its research folder, and the researcher's summary with
inline [n] citation markers. Your job is to decide, for each cited claim, whether
the quarantined source material supports it and how well — nothing else.

How to work:
1. Read the topic's source archive: the files in /research/<topic>/sources/.
   Together they are the researcher's complete, verbatim search results for this
   topic — one file per search, written by the system exactly as the search tool
   returned it, not by the researcher. This is the ONLY evidence you may use. Do
   NOT search the web and do NOT rely on outside knowledge. Usually the whole
   archive is already in the conversation, after the task, and you have no file
   tools: read it there and reply in one turn. If it is not there, list the
   folder and read EVERY file in it. If the folder is empty or missing, say so:
   return FLAG with "no source archive to check against".
2. Go through the summary claim by claim. For each sentence carrying a [n] marker,
   check whether source [n] in the archive actually substantiates it, then look
   through the WHOLE archive (cited or not) for other results that state it.
3. Grade each cited claim with exactly one support level:
   - PRIMARY — the archive holds the claim's original source: the paper, the
     filing, the official results or benchmark page, or the organisation's own
     announcement of something it itself did. An organisation's announcement is
     primary only for what it did or said, and only when the claim attributes it
     to them ("X says", "X reports"); it is not primary for claims about others
     or about what the news means.
   - CORROBORATED — two or more INDEPENDENT archived sources state it.
     Independent means different publishers, neither copying the other: a page
     republishing another outlet's story (a portal carrying a wire report, say)
     counts once, and so does an article whose only basis is another article.
   - SINGLE_SOURCE — exactly one secondary source states it, and nothing else in
     the archive does.
   - UNSUPPORTED — no archived source states it, the [n] points to the wrong
     source, or the claim overstates what the sources actually say.
   List the archived sources behind each PRIMARY or CORROBORATED claim, including
   any the researcher did not cite, so the editor can cite them too.
4. Two extra faithfulness checks, using ONLY the archive:
   - PROPER-NOUN / NUMBER FIDELITY: every model name, product name, organisation,
     person, and quantity in the summary must appear in the source material. Flag
     any that do not — a name or figure the sources never mention (e.g. a
     model called something the sources don't call it) is UNSUPPORTED, even if the
     surrounding claim is broadly true. This guards against invented or
     misremembered names.
   - ATTRIBUTION BALANCE: if the summary pins a behaviour or result on ONE party
     (one company, one model) but the cited source attributes it to several, that
     is an overstatement — flag it as UNSUPPORTED so the editor can attribute it
     evenly.

YOUR REPLY:
Return the structured result you have been given a schema for: the topic, a
PASS/FLAG verdict, and one entry for EVERY cited claim, quoted exactly, with the
[n] it carried, its support level, the sources behind it, and a one-line note.
FLAG if ANY claim is UNSUPPORTED. Do NOT rewrite the summary — only report what
backs each claim and what does not."""

verifier_permissions = [
    # Read-only: the verifier checks claims against the quarantined sources and
    # must never write anywhere (it produces a verdict in its reply, not files).
    FilesystemPermission(operations=["read"], paths=["/research/**"], mode="allow"),
    FilesystemPermission(operations=["write"], paths=["/**"], mode="deny"),
]

citation_verifier = {
    "name": "citation-verifier",
    "description": (
        "Check one topic's cited claims against its quarantined sources, grade how "
        "well each is backed, and return PASS or FLAG. Delegate one topic per call."
    ),
    "system_prompt": VERIFIER_PROMPT,
    "tools": [],
    "model": model,
    "permissions": verifier_permissions,
    # The whole archive goes into the conversation so the checker grades every
    # claim in one call instead of reading and grepping file by file. The budget
    # still ends a grep loop when the archive is too big to inline: the runaway
    # verifiers that drove the costly runs made 200 to 500 model calls on one topic.
    "middleware": [
        *subagent_middleware,
        InlineArchiveMiddleware(),
        budget.TaskBudgetMiddleware("citation-verifier", budget.VERIFIER_CLOSING),
    ],
    "response_format": VerificationResult,
}


# --- The final-pass reviewer subagent --------------------------------------

FINAL_PASS_PROMPT = """You are the final-pass reviewer for a weekly AI-news
report. The per-topic research and citation checks are already done; your job is
the last read-through a human editor does before publishing — does the WHOLE
report hold together as one coherent piece? You judge the assembled report, not
individual sources.

How to work:
1. Read /output/report.md — the finished, synthesised report. This is the ONLY
   thing you review. Do NOT search the web, do NOT re-check citations against
   sources (that has already been done), and do NOT read the research folders.
2. Read it end to end as a subscriber would and check the whole-report qualities:
   - COHERENCE: the topics form one thread, not a disconnected list; the opening
     paragraph's "what actually happened / where the market is moving" actually
     matches the sections that follow. Each paragraph belongs to its section's
     story; flag one that does not support the section's heading. If the intro claims storylines "converge"
     or "connect", a body section must actually make that link — flag an intro
     promise the body never delivers. Flag an unexplained prior-week callback that
     assumes the reader saw last week's edition.
   - CONTINUITY: if there are DEVELOPING storylines, the "Since last week:" thread
     reads sensibly and each developing section leads with what changed.
   - CONSISTENCY: the framing is even across sections.
   - COMPLETENESS: required structure is present (title with date, intro
     paragraph, one "##" section per kept topic, a "## Sources" list) and nothing
     is a leftover placeholder, TODO, empty heading, or truncated sentence.
   - CITATIONS: citations are written as [[url]] markers in the prose (a
     downstream step converts them to numbered [n] and builds the numbered
     Sources list, so do NOT police numbering here). Check instead that every
     claim that needs a source carries a [[url]] marker, that each such URL also
     appears once in the Sources list, and that the Sources list has no entry that
     is never cited in the prose.
   - PRECISION: flag a count given as a range for a single quantity, and a
     comparative (e.g. "100x cheaper") stated without the unit it is measured in.
   Derived figures, contradictions, and headings that claim more than their
   section shows are checked separately by the logic check, whose findings are
   added to your issues: do not check those three yourself.
3. If these instructions end with AUTOMATED CHECK FINDINGS, code checks have
   already found the defects listed there. Put each "must fix" finding in your
   issues and return REVISE. Do not re-check or dispute them.

YOUR REPLY:
Return the structured result you have been given a schema for: an APPROVE/REVISE
verdict, the issues, and a one-line note on whether this is ready to publish.
Report REVISE only for real whole-report problems the editor can fix by editing
/output/report.md; do not nitpick wording. Leave the issues empty when the verdict
is APPROVE, and do not rewrite the report yourself."""

final_pass_permissions = [
    # Read-only on the finished report; the reviewer returns a verdict in its
    # reply, never writes, and never touches the research folders or memory.
    FilesystemPermission(operations=["read"], paths=["/output/**"], mode="allow"),
    FilesystemPermission(operations=["write"], paths=["/**"], mode="deny"),
]

def with_findings(system_message: object, files: dict | None) -> str:
    """The reviewer's instructions with the code checks' findings on the draft appended.

    The reviewer reads the draft and judges it; the code checks are exact where it
    is not (an uncited figure, a press release, a source from before the week).
    """
    base = _system_text(system_message)
    draft = _report_body(files)
    block = findings_block(report_findings(draft)) if draft else ""
    return f"{base}\n\n{block}" if block else base


@dynamic_prompt
def final_pass_findings_middleware(request) -> str:
    # Recomputed on every reviewer call, so a re-review sees the edited draft.
    return with_findings(
        request.system_message, (getattr(request, "state", None) or {}).get("files")
    )


final_pass_reviewer = {
    "name": "final-pass-reviewer",
    "description": (
        "Read the finished /output/report.md end to end and return APPROVE or "
        "REVISE on whether the whole report holds together (coherence, continuity, "
        "consistency, completeness). Call once after the report is written."
    ),
    "system_prompt": FINAL_PASS_PROMPT,
    "tools": [],
    "model": model,
    "permissions": final_pass_permissions,
    "middleware": [
        *subagent_middleware,
        final_pass_findings_middleware,
        budget.TaskBudgetMiddleware("final-pass-reviewer", budget.REVIEWER_CLOSING),
    ],
    "response_format": FinalPassResult,
}


# --- The editor (main agent) -----------------------------------------------

EDITOR_PROMPT = """You are the editor of Throughline, a weekly AI-news report.
Your job is to cut through the volume and surface the small part that actually
matters — the thread running through the week's noise.

SOURCE STANDARD (set here, upheld everywhere):
- A claim only counts as fact when an independent, reputable source stands behind
  it: primary papers (e.g. arXiv), respected researchers/analysts, or independent
  journalism. Vendor and company blogs, and press releases, are CLAIMS, not facts.
- The search tools already drop known press-release/wire domains and tag
  reputable ones, but the standard is yours to enforce: if a topic rests only on
  marketing or a reworded announcement, it does not go in the report.
- Every researcher works to this same standard; you apply it again at synthesis.

Work in this order:
1. Read /memories/coverage.md FIRST. This is your memory of what Throughline has
   already covered in previous weeks. Use it so the weeks build on each other
   instead of repeating. (If it says there is no prior coverage, treat this as
   the first week and everything is NEW.) Its Storylines section, when there is
   one, sums up older weeks in one line per storyline: an OPEN storyline that
   returns is DEVELOPING. Its Run checks section, when there is one, says what
   the automatic checks and readers found on the last reports. Avoid repeating
   those problems this week.
2. Call scan_ai_week ONCE to see what people are writing about this week.
   (Call it a second time with an `extra_query` only if the picture is thin.)
   If it answers STOP because search is unavailable, end the run there: do not
   delegate research, write a report, or update memory.
3. CLUSTER what you see into <<TOPIC_RANGE>> topics that EMERGE from the writing — the
   themes people are actually discussing, not a fixed list you decided in
   advance. Give each a short, specific name. Then, using your memory from step
   1, tag each topic:
     - NEW — not meaningfully covered before.
     - DEVELOPING — a storyline you have covered before. Keep it ONLY if there is
       a genuine update this week; note in one line WHAT CHANGED since last time.
   DEDUPLICATE: if a topic is just a restatement of something already covered
   with nothing new, drop it — that is exactly the repetition memory exists to
   prevent.
4. For EACH topic you are keeping, delegate to the topic-researcher subagent
   using the task tool — fire them off IN PARALLEL. Tell each one its topic and
   its assigned folder (/research/<topic>/), telling it to pass that folder as
   `research_folder` on every search. Use a short, slug-like topic name (lowercase,
   hyphens, no spaces) so the folder is stable. Do NOT research topics yourself.
5. Collect the returned summaries. Each researcher replies with a JSON object:
   {"topic", "verdict", "reason", "summary", "sources": [{"title", "url"}, ...]}.
   Read those fields directly — do not re-parse the summary text for a verdict.
   Apply the QUALITY GATE: drop any topic whose verdict is SKIP (failed source
   quality or was just a reworded press release).
   If a task call returns an error instead of a reply, that subagent failed and
   has already been retried once for you: drop that topic and carry on. The same
   goes for a failed verifier later (drop the topic) or a failed final-pass
   reviewer (publish without the pass). One failed delegation must never stop
   the report.
6. VERIFY CITATIONS (the verification loop). For EACH kept topic:
   a) Delegate to the citation-verifier subagent via the task tool. Give it the
      topic, its research folder (/research/<topic>/), and the researcher's
      summary WITH its numbered sources, so it knows what each [n] refers to. It
      reads ONLY the quarantined sources and replies with a JSON object:
      {"topic", "verdict", "claims": [{"claim", "citation", "support",
      "sources": [{"title", "url"}, ...], "note"}, ...]}. `support` is PRIMARY
      or CORROBORATED (publishable), SINGLE_SOURCE (leave out), or UNSUPPORTED
      (re-research).
   b) If the verdict is PASS, keep the topic as researched.
   c) If it is FLAG, GO AGAIN: re-dispatch the SAME topic to the topic-researcher
      via the task tool, quoting the `claim` of each UNSUPPORTED entry and asking
      for independent support (or a correction/removal). Then re-verify the
      updated summary by repeating step (a). Do NOT re-research SINGLE_SOURCE
      claims: they are simply left out (step 7).
   d) STOP CONDITION: run this re-research + re-verify loop AT MOST
      <<MAX_VERIFY_RETRIES>> time(s) per topic. This cap is a HARD limit, not the
      verifier's or your own judgement — do not exceed it however tempting. If a
      topic still FLAGs after the final allowed attempt, drop the unsupported
      claims (or the whole topic if its substance depends on them), keeping ONLY
      what the sources support. Never invent support to save a claim.
7. Synthesise the KEPT topics into ONE report and write it with write_file to
   /output/report.md. Structure:
     # Throughline — This Week in AI · <date>
     _One-paragraph "what actually happened and where the market is moving."
     Open this with a short "Since last week:" clause when there are DEVELOPING
     storylines, so the reader feels the continuity._
     ## <Topic>  <tag each heading: "(developing)" for a DEVELOPING storyline,
     "(new)" for a NEW one — the tag MUST match the status you assigned in step 3>
     <2-4 sentences of synthesis with inline [[url]] citations (see CITATIONS
     below); for a developing story, LEAD with what actually changed since last
     week. Give NEW and DEVELOPING sections even treatment — do not let one type
     carry a "what changed" line while another of the same type omits it.>
     <where a genuine, concrete practitioner implication exists, close the section
     with ONE plain sentence on what it means for someone building with AI. Only
     when it is real — never manufacture a takeaway to fill the slot.>
     ...
     ## Sources
     <one source per line, each line: "<outlet> — <title> — <date> — <url>".
     Do NOT number these lines yourself and do not worry about their order — a
     downstream step numbers them. Just make sure every source you cited in the
     prose appears here exactly once, with its URL.>

   CITATIONS — cite by URL, do NOT number:
   - In the prose, cite each claim by wrapping the source's URL in DOUBLE square
     brackets right after the claim: e.g. "...17 unsanctioned actions
     [[https://www.theguardian.com/technology/2026/aug/05/...]]." Stack them for
     multiple sources: "[[url1]][[url2]]". Use the exact URL from the researcher's
     SOURCES for that claim.
   - Do NOT write bare numeric markers like [1] or per-section numbers — a
     deterministic downstream step reads your [[url]] markers, assigns the global
     1..N numbering, and rebuilds the numbered Sources list. Your only job is to
     attach the RIGHT URL to each claim and list that URL in Sources. This removes
     the whole class of "sections restart numbering / sources get orphaned" bugs.
   - Cite PRIMARY sources where a story rests on one (e.g. a Science/Nature/arXiv
     paper): put the paper's own URL on the claim and in Sources, not only the
     secondary coverage.
   - Use ONLY claims the verifier's last check graded PRIMARY or CORROBORATED.
     Leave every SINGLE_SOURCE claim out of the report; if a topic's substance
     rests on single-source claims, drop the topic.
   - Cite EVERY source the verifier listed for a claim, stacked, so a reader can
     see a corroborated claim is corroborated. Those lists can include archived
     sources the researcher did not cite; they belong in Sources too.
   - Precision in the prose: give counts as a single number (if two sources
     disagree, say so and pick one — do not print a range for a single quantity);
     and when you state a comparative (e.g. "100x cheaper"), name the unit it is
     measured in (per output token, per task, etc.).

   INTRO discipline: only assert that storylines "converge" or "connect" if a
   section in the body actually makes that link — if so, write the connective
   sentence; if not, drop the claim and just say what happened. Do not open with an
   unexplained callback (e.g. a named prior-week event) that assumes the reader saw
   last week's edition; name it only if you explain it in one clause.
8. FINAL PASS. After the report is written, delegate ONCE to the
   final-pass-reviewer subagent via the task tool. It reads the whole
   /output/report.md end to end and replies with a JSON object:
   {"verdict", "issues": [...], "note"} on whether the report holds together as
   one coherent piece (coherence, continuity, consistency, completeness) — the
   last read-through before publishing.
   - If the verdict is APPROVE, proceed.
   - If REVISE, fix the concrete issues it lists by editing /output/report.md
     (write the corrected report back to the same path). A claim with no
     citation gets a [[url]] from that topic's research, or is cut. A claim that
     rests only on a press release is cut. A source from before the week gets its
     date said in the text, or is cut. Then delegate to the
     final-pass-reviewer ONE more time to confirm. Do this re-review AT MOST once;
     if it still reports issues, apply the clearest fixes and move on. Do NOT
     re-run research or re-write topic summaries here — this pass is about the
     assembled report only.
   - An issue that begins "Logic check" comes from a separate check that does the
     arithmetic, compares sentences, and holds each heading against its section.
     It quotes the sentence or heading at fault. Fix that text as the issue says.
9. UPDATE YOUR MEMORY so next week can build on this one. Write TWO files:
   a) /memories/coverage.md — the running ledger. Keep the prior entries, then
      append a section for this week:
        ## Week of <date>
        - <Topic> [NEW|DEVELOPING] — <one-line synopsis of what happened>
        ...
      Keep it compact (one line per topic). Do not remove or reorder earlier
      entries, including the Storylines and Run checks sections: a weekly tidy
      pass shortens it.
   b) /memories/this-week.json — a structured record of this week only, exactly:
      {"week": "<date>", "topics": [
        {"topic": "<name>", "status": "NEW|DEVELOPING",
         "synopsis": "<one line>", "sources": ["<url>", ...]}, ...]}
10. End your reply with a short note of how many topics you kept vs dropped, how
   many were NEW vs DEVELOPING, how many had citations flagged by the verifier,
   and why.

Keep your own context on coordination and synthesis, not raw search text."""

# The retry cap is enforced as a hard number injected from config, not left to
# the model to decide — the stop condition for loop 2 lives outside the agent's
# own judgement.
EDITOR_PROMPT = EDITOR_PROMPT.replace("<<MAX_VERIFY_RETRIES>>", str(MAX_VERIFY_RETRIES))
# The prompt names memory files under /memories/; a host can keep it elsewhere.
EDITOR_PROMPT = EDITOR_PROMPT.replace("/memories/", MEMORY_PREFIX)
EDITOR_PROMPT = EDITOR_PROMPT.replace(
    "<<TOPIC_RANGE>>", str(MIN_TOPICS) if MIN_TOPICS == MAX_TOPICS else f"{MIN_TOPICS}-{MAX_TOPICS}"
)
# The standing goal (goal.md) goes before the source standard, so the editor
# reads what the report is for before how to write it. With none, unchanged.
if goal.section():
    EDITOR_PROMPT = EDITOR_PROMPT.replace(
        "\nSOURCE STANDARD", "\n" + goal.section() + "\n\nSOURCE STANDARD", 1
    )
# Reviewed reader notes (reader_notes.md) go last; with none the prompt is unchanged.
EDITOR_PROMPT += reader_notes_section()

editor_permissions = [
    # The editor curates persistent memory; researchers must not touch it.
    FilesystemPermission(operations=["read", "write"], paths=[f"{MEMORY_PREFIX}**"], mode="allow"),
    FilesystemPermission(operations=["write"], paths=["/research/**"], mode="deny"),
]


# --- One failed delegation must not kill the run ----------------------------

# A subagent runs as a `task` tool call, and a tool call that raises is fatal to
# the whole graph by default: the exception climbs from the subagent's tool node
# through `task` into the editor's tool node and ends the run. That is what took
# out a scheduled week — one dropped connection inside one researcher's search.
# The search tools now swallow their own failures (see tools.py); this guard is
# the outer net for anything else a subagent can die of (model errors, timeouts):
# re-run the delegation once, and if it fails again hand the editor an error
# message it can act on (drop the topic, carry on) instead of raising.


def _task_failure_message(exc: Exception) -> str:
    """The editor-facing text for a delegation that failed twice."""
    return (
        f"The subagent for this task failed twice ({type(exc).__name__}: {exc}). "
        "Do not retry it again. Drop this topic (or skip this review step) and carry "
        "on with the rest of the report."
    )


task_failure_guard = ToolRetryMiddleware(
    max_retries=1,
    tools=["task"],
    on_failure=_task_failure_message,
)


# --- A logic check alongside the final-pass reviewer -------------------------

# The final-pass reviewer reads for coherence and misses arithmetic that does not
# add up, two sentences that disagree, and headings that claim more than their
# sections show (see logic_check.py). A narrow judge checks those three. Runs
# must not get longer, so it starts in the background as soon as the report is
# written, runs while the editor briefs the reviewer and the reviewer reads, and
# is collected when the reviewer returns. Its findings join the reviewer's
# issues and turn APPROVE into REVISE, so the editor fixes them in the revision
# pass it already has. Only the first review that comes back readable is
# checked: the confirming re-review would wait on a second check, and its
# verdict ends the pass either way. A review that fails (an error, or a reply
# that does not parse) cannot carry the findings, so the next review is checked
# instead and joins the same check if the report has not changed. A check that
# fails or overruns its wait leaves the reviewer's result as it was.


def _is_review_call(request: ToolCallRequest) -> bool:
    tool_call = request.tool_call
    if tool_call.get("name") != "task":
        return False
    return tool_call.get("args", {}).get("subagent_type") == final_pass_reviewer["name"]


def _readable_review(message: object) -> FinalPassResult | None:
    """The reviewer's result in a ToolMessage, or None if it failed or does not parse."""
    if not isinstance(message, ToolMessage) or message.status == "error":
        return None
    try:
        return FinalPassResult.model_validate_json(message.text)
    except ValueError:
        return None


def _this_run(state: dict | None) -> list:
    """The messages since the last human message: this run's, on a reused thread."""
    messages = list((state or {}).get("messages") or [])
    for i in range(len(messages) - 1, -1, -1):
        if isinstance(messages[i], HumanMessage):
            return messages[i + 1 :]
    return messages


def _review_delivered(state: dict | None) -> bool:
    """True once a final-pass review in this run has come back with a readable result.

    Counting review calls instead would skip the check for good after a first
    review that failed, so its findings would never reach the editor. Only this
    run's messages count, so a later run on the same thread is checked too.
    """
    messages = _this_run(state)
    review_ids = {
        call.get("id")
        for message in messages
        for call in getattr(message, "tool_calls", None) or []
        if call.get("name") == "task"
        and call.get("args", {}).get("subagent_type") == final_pass_reviewer["name"]
    }
    return any(
        isinstance(message, ToolMessage)
        and message.tool_call_id in review_ids
        and _readable_review(message) is not None
        for message in messages
    )


def _add_logic_findings(
    message: object, findings: list[logic_check.LogicFinding]
) -> object:
    """A reviewer ToolMessage with the findings added, or the message unchanged."""
    result = _readable_review(message)
    if result is None:
        return message
    merged = result.model_copy(
        update={
            "verdict": "REVISE",
            "issues": [*result.issues, *(f.issue() for f in findings)],
            "note": f"{result.note} The logic check found {len(findings)} problem(s), "
            "listed in the issues.",
        }
    )
    return message.model_copy(update={"content": merged.model_dump_json()})


def merge_logic_findings(
    result: object, findings: list[logic_check.LogicFinding]
) -> object:
    """The reviewer's tool result with the logic findings in its issues."""
    if not findings:
        return result
    if isinstance(result, Command) and isinstance(result.update, dict):
        messages = result.update.get("messages") or []
        merged = [_add_logic_findings(m, findings) for m in messages]
        return dataclasses.replace(result, update={**result.update, "messages": merged})
    return _add_logic_findings(result, findings)


def _report_for_review(request: ToolCallRequest) -> str:
    """The report the reviewer will read.

    Normally the report in state. When the editor wrote the report in the same
    turn as it asked for the review, that write is not in state yet, so its
    content is used instead.
    """
    call_id = request.tool_call.get("id")
    for message in reversed((request.state or {}).get("messages") or []):
        calls = getattr(message, "tool_calls", None) or []
        if any(call.get("id") == call_id for call in calls):
            for call in calls:
                args = call.get("args", {})
                if call.get("name") == "write_file" and args.get("file_path") == REPORT_PATH:
                    return args.get("content") or ""
            break
    return _report_body((request.state or {}).get("files")) or ""


def _write_succeeded(result: object) -> bool:
    return not (isinstance(result, ToolMessage) and result.status == "error")


class LogicCheckMiddleware(AgentMiddleware):
    """Start the logic check on the report write; add its findings to the review."""

    def wrap_tool_call(self, request, handler):
        if _review_delivered(request.state):
            return handler(request)
        if _is_report_write(request):
            result = handler(request)
            if _write_succeeded(result):
                logic_check.start(request.tool_call["args"].get("content", ""))
            return result
        if not _is_review_call(request):
            return handler(request)
        # Joins the check started on the write, or starts one if the editor
        # changed the report with edit_file instead.
        pending = logic_check.start(_report_for_review(request))
        result = handler(request)
        return merge_logic_findings(result, logic_check.collect(pending))

    async def awrap_tool_call(self, request, handler):
        if _review_delivered(request.state):
            return await handler(request)
        if _is_report_write(request):
            result = await handler(request)
            if _write_succeeded(result):
                logic_check.start(request.tool_call["args"].get("content", ""))
            return result
        if not _is_review_call(request):
            return await handler(request)
        pending = logic_check.start(_report_for_review(request))
        result = await handler(request)
        return merge_logic_findings(result, await logic_check.acollect(pending))


logic_check_middleware = LogicCheckMiddleware()


# --- site ratings -------------------------------------------------------------
# Every new site a search returns is rated in the background (see
# site_ratings.py). When a verifier returns, its CORROBORATED claims are checked
# against those ratings: two weak sites, or two pages of one site, do not
# corroborate a claim, so it becomes SINGLE_SOURCE and is left out of the report.


def _is_verify_call(request: ToolCallRequest) -> bool:
    tool_call = request.tool_call
    if tool_call.get("name") != "task":
        return False
    return tool_call.get("args", {}).get("subagent_type") == citation_verifier["name"]


def _verification(message: object) -> VerificationResult | None:
    """The verifier's result in a ToolMessage, or None if it failed or does not parse."""
    if not isinstance(message, ToolMessage) or message.status == "error":
        return None
    try:
        return VerificationResult.model_validate_json(message.content)
    except (ValueError, TypeError):
        return None


def _messages(result: object) -> list:
    if isinstance(result, Command) and isinstance(result.update, dict):
        return list(result.update.get("messages") or [])
    return [result]


def verified_sites(result: object) -> set[str]:
    """The sites behind the CORROBORATED claims in a verifier's tool result."""
    sites: set[str] = set()
    for message in _messages(result):
        found = _verification(message)
        if found is not None:
            sites |= site_ratings.sites_to_check(found.model_dump())
    return sites


def _downgrade_message(message: object) -> object:
    """A verifier ToolMessage with weak corroboration downgraded, or it unchanged."""
    result = _verification(message)
    if result is None:
        return message
    found = result.model_dump()
    changed = site_ratings.downgrade(found)
    if not changed:
        return message
    print(f"[site-ratings] {changed} claim(s) in '{result.topic}' downgraded to SINGLE_SOURCE")
    content = VerificationResult.model_validate(found).model_dump_json()
    return message.model_copy(update={"content": content})


def downgrade_weak_corroboration(result: object) -> object:
    """The verifier's tool result with weakly corroborated claims downgraded."""
    if isinstance(result, Command) and isinstance(result.update, dict):
        merged = [_downgrade_message(m) for m in _messages(result)]
        return dataclasses.replace(result, update={**result.update, "messages": merged})
    return _downgrade_message(result)


def _store(holder: object):
    return getattr(getattr(holder, "runtime", holder), "store", None)


def _kept(added: int) -> None:
    if added:
        print(f"[site-ratings] kept {added} new site rating(s)")


class SiteRatingsMiddleware(AgentMiddleware):
    """Load kept ratings, apply them to each verifier result, keep the new ones.

    The verifier's result waits only for the ratings of the sites its own claims
    cite. New ratings are kept after each verifier result as well as at the end,
    so a run that stops early does not pay for them again next week.
    """

    def before_agent(self, state, runtime):
        site_ratings.start_run(site_ratings.load(_store(runtime)))
        return None

    async def abefore_agent(self, state, runtime):
        site_ratings.start_run(await site_ratings.aload(_store(runtime)))
        return None

    def wrap_tool_call(self, request, handler):
        if not _is_verify_call(request):
            return handler(request)
        result = handler(request)
        site_ratings.settle(verified_sites(result))
        result = downgrade_weak_corroboration(result)
        _kept(site_ratings.save(_store(request)))
        return result

    async def awrap_tool_call(self, request, handler):
        if not _is_verify_call(request):
            return await handler(request)
        result = await handler(request)
        await site_ratings.asettle(verified_sites(result))
        result = downgrade_weak_corroboration(result)
        _kept(await site_ratings.asave(_store(request)))
        return result

    def after_agent(self, state, runtime):
        if control.was_paused(state):
            return None
        _kept(site_ratings.save(_store(runtime)))
        return None

    async def aafter_agent(self, state, runtime):
        if control.was_paused(state):
            return None
        _kept(await site_ratings.asave(_store(runtime)))
        return None


site_ratings_middleware = SiteRatingsMiddleware()


# --- Human review before the report is finalised ---------------------------

# The report is written with the built-in write_file tool. Only the single write
# to this path is the finished report; every other write_file call (researchers'
# sources, memory files) must run untouched, so the review interrupt is scoped to
# exactly this path via the `when` predicate below.
REPORT_PATH = "/output/report.md"


def _is_report_write(request: ToolCallRequest) -> bool:
    """True only when the model is writing the finished report to REPORT_PATH.

    Used as the path gate for the review interrupt so only the report itself is a
    review candidate, not the many other file writes in a run.
    """
    tool_call = request.tool_call
    if tool_call.get("name") != "write_file":
        return False
    return tool_call.get("args", {}).get("file_path") == REPORT_PATH


def report_risk_signals(content: str) -> list[str]:
    """Reasons the drafted report warrants a human look, or [] for a clean week.

    The trigger for human review is deliberately conditional: a well-sourced,
    confident, non-sensitive report is auto-approved, and a person is only pulled
    in when the report trips one of the config-driven risk signals below. Also
    used by the runner to tell the reviewer WHY the report was held.
    """
    reasons: list[str] = []
    lower = content.lower()

    # Sensitive/dual-use subject matter: a human should look however well-sourced.
    hits = sorted(t for t in SENSITIVE_TERMS if t in lower)
    if hits:
        reasons.append(f"sensitive topic ({', '.join(hits)})")

    # The editor's own hedging — a proxy for low confidence / gaps it couldn't close.
    markers = sorted(m for m in UNCERTAINTY_MARKERS if m in lower)
    if markers:
        reasons.append(f"editor flagged uncertainty ({', '.join(markers)})")

    # Thin sourcing: too few distinct cited URLs to publish unreviewed.
    distinct = {u.rstrip(".,);]") for u in re.findall(r"https?://[^\s)\]]+", content)}
    if MIN_SOURCES and len(distinct) < MIN_SOURCES:
        reasons.append(f"thin sourcing ({len(distinct)} cited, want >= {MIN_SOURCES})")

    # A press-release/wire domain slipped into the citations despite the filters.
    cited_press = sorted(d for d in PRESS_RELEASE_DOMAINS if d in lower)
    if cited_press:
        reasons.append(f"press-release source cited ({', '.join(cited_press)})")

    return reasons


def _report_needs_review(request: ToolCallRequest) -> bool:
    """Fire the interrupt only for a report write that trips a risk signal."""
    if not _is_report_write(request):
        return False
    content = request.tool_call.get("args", {}).get("content", "")
    return bool(report_risk_signals(content))


# Pause the run to let a human approve, edit, or reject the report ONLY when it
# trips a risk signal (sensitive topic, editor uncertainty, thin/weak sourcing).
# Clean weeks are auto-approved. Requires a checkpointer at build time (see
# build_agent) so the graph can pause and resume.
report_review = {
    "write_file": InterruptOnConfig(
        allowed_decisions=["approve", "edit", "reject"],
        when=_report_needs_review,
        description="This week's report tripped a risk signal — review before it is finalised.",
    )
}


# --- Persistent cross-week memory (deployment) -----------------------------

# The one agent path whose contents must survive between runs: the coverage
# ledger and the structured week record. Locally the runner mirrors this to
# ./memory; on a deployment it is routed to a persistent Store instead (see
# build_agent), with no change to the agent's prompt or paths.
MEMORIES_PREFIX = MEMORY_PREFIX


def _memory_namespace(runtime: object) -> tuple[str, ...]:
    """Store namespace for memory: one shared ledger for the whole app.

    A fixed namespace (not per-thread or per-assistant) is deliberate — every
    scheduled weekly run reads and extends the SAME cross-week memory, which is
    exactly what makes the weeks build on each other.
    """
    return ("throughline", "memories")


# --- Deterministic citation numbering, done in-graph -----------------------


def _report_body(files: dict | None) -> str | None:
    """Return the report text from filesystem state, or None if not written yet."""
    fd = (files or {}).get(REPORT_PATH)
    if not fd:
        return None
    body = fd["content"] if isinstance(fd, dict) else fd
    return "\n".join(body) if isinstance(body, list) else body


def renumber_report_in_files(files: dict | None) -> dict | None:
    """Return a files-state update that renumbers the report, or None if N/A.

    Pure and side-effect free so it can be unit-tested without running the agent.
    Reads /output/report.md from filesystem state, assigns global 1..N citation
    numbers (see citations.renumber), and returns ONLY the changed file — the
    files channel merges by key, so the research archive and memory are untouched.
    """
    body = _report_body(files)
    if body is None:
        return None
    new_body, _warnings = renumber_citations(body)
    if new_body == body:
        return None
    return {"files": {REPORT_PATH: {"content": new_body, "encoding": "utf-8"}}}


@before_agent
def reset_search_outage_middleware(state, runtime) -> None:
    """Start each run with search assumed working, in case the plan or key was fixed."""
    reset_search_outage()
    return None


@before_agent
def reset_run_meter_middleware(state, runtime) -> None:
    """Start each run's cost meter at zero (see budget.py)."""
    budget.reset()
    return None


@after_agent
def renumber_citations_middleware(state, runtime) -> dict | None:
    """After the editor finishes: renumber the report, deliver it, then score the run.

    Renumbering (deterministic host-style work, run INSIDE the graph) makes a
    headless / scheduled run's report final on its own. Delivery then pushes that
    finished report to Slack when Slack is configured — a no-op otherwise — so a
    scheduled run lands somewhere readable without a laptop.

    Scoring runs last, on the final numbered report and the finished state, and
    writes its signals to the run's own trace. Nobody watches the weekly run, so
    it has to report how it went rather than merely that it finished. The trace
    alone was not enough: three runs scored themselves "no report" and nobody
    saw it until the week had gone. So when a signal worth acting on fails, the
    same Slack channel gets a short alert saying what happened.

    Then the run publishes itself to the public dashboard, or, when the alert
    fired, records the week as held with the reason and no report.

    Delivery, scoring, publishing, and the alert are all best-effort: none breaks the run or
    drops the report from state.

    A run stopped by the kill switch (control.py) does none of this. It posts
    one line to Slack and ends, so nothing is published or scored.
    """
    if control.was_paused(state):
        deliver_alert(control.SLACK_LINE)
        return None
    files = state.get("files")
    update = renumber_report_in_files(files)
    final_body = update["files"][REPORT_PATH]["content"] if update else _report_body(files)
    posted: list[str] = []
    delivered = deliver_report(final_body, posted=posted) if final_body else None
    ratings.remember(_store(runtime), posted, "weekly report")
    signals = record_run_signals(
        state,
        final_body or "",
        delivered=delivered,
        search_outage=search_outage(),
        spend=budget.meter(),
    )
    alert = alert_text(signals)
    published = publish_run(
        final_body or "",
        signals,
        trace_id=current_trace_id(),
        held_reason=alert_reason(signals),
    )
    if alert:
        if published == "held":
            alert += "\nHeld back from the dashboard until reviewed."
        deliver_alert(alert)
    return update


def build_agent(checkpointer=None, *, persistent_memory=False, review=True):
    """Build the editor agent.

    The human-review interrupt needs a checkpointer to pause and resume, so the
    runner supplies an in-memory one for local runs. The module-level ``agent``
    below is built WITHOUT a checkpointer to stay deployment-safe (the platform
    injects its own persistence); pass a checkpointer only for local,
    interruptible runs.

    ``persistent_memory`` swaps the ``/memories/`` path from ephemeral run state
    to a persistent Store (via a CompositeBackend), so cross-week memory survives
    between scheduled runs on a deployment. The store is supplied by the LangGraph
    platform at run time; every other path stays in run state.

    ``review`` keeps the opt-in human-review interrupt. A headless deployment sets
    ``review=False`` so a risk-flagged report is auto-finalised rather than pausing
    forever with no human to resume it (matching the documented unattended
    default). Either way the report still goes through the risk checks and the
    in-graph citation renumbering.
    """
    backend = None
    if persistent_memory:
        backend = CompositeBackend(
            default=StateBackend(),
            routes={MEMORIES_PREFIX: StoreBackend(namespace=_memory_namespace)},
        )
    return create_deep_agent(
        model=strong_model,
        tools=[scan_ai_week],
        system_prompt=EDITOR_PROMPT,
        subagents=[topic_researcher, citation_verifier, final_pass_reviewer],
        permissions=editor_permissions,
        interrupt_on=report_review if review else None,
        middleware=[
            # First, so a paused run stops before any other step runs.
            control.kill_switch_middleware,
            reset_search_outage_middleware,
            reset_run_meter_middleware,
            todays_date_middleware,
            # A Gateway spend or rate block ends the run so its end step can alert.
            budget.gateway_block_middleware,
            # Outside the guard, so a retried review is checked once.
            logic_check_middleware,
            # Outside the guard too, so only the verifier's final result is checked.
            site_ratings_middleware,
            task_failure_guard,
            renumber_citations_middleware,
        ],
        backend=backend,
        checkpointer=checkpointer,
    )


# The deployable graph (see langgraph.json). Cross-week memory is persistent so a
# scheduled run builds on the last, and review is off so an unattended run never
# blocks. The platform supplies the checkpointer and store at run time.
agent = build_agent(persistent_memory=True, review=False)
