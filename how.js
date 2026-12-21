"use strict";

// How it works. Read-only, like the rest of the dashboard: it reads the JSON files
// the runs publish to data/ and explains each part of the diagram with what it
// did in the week picked. Text from the data (topic names, watch-list notes) comes
// from web search, so it only ever goes in via textContent.

{
  const NS = "http://www.w3.org/2000/svg";
  const MOTION = window.matchMedia("(prefers-reduced-motion: no-preference)").matches;
  if (MOTION) document.documentElement.classList.add("motion");

  const data = { runs: [], byDate: new Map(), files: new Map(), watching: null, date: null };

  // --- dates (all date-only strings are UTC days) ----------------------------------

  const day = (iso) => new Date(iso + "T00:00:00Z");
  const addDays = (iso, n) => { const d = day(iso); d.setUTCDate(d.getUTCDate() + n); return d.toISOString().slice(0, 10); };
  const fmt = (iso, opts) => day(iso).toLocaleDateString("en-GB", { timeZone: "UTC", ...opts });
  const short = (iso) => fmt(iso, { day: "numeric", month: "short" });
  const long = (iso) => fmt(iso, { weekday: "long", day: "numeric", month: "long" });
  const today = (() => { const d = new Date(); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`; })();

  const pct = (x) => `${Math.round(x * 100)}%`;
  const num = (x) => (typeof x === "number" && isFinite(x) ? x : null);
  const plural = (n, one, many) => `${n} ${n === 1 ? one : many}`;

  // --- the shared memory dots on the week diagram ---------------------------------

  const RAILS = { "m-news": 348, "m-ledger": 384, "m-watch": 420, "m-ratings": 456, "m-pause": 492 };
  const X = { report: 235, trends: 350, tue: 452, wed: 577, thu: 702, fri: 827, sat: 925, tidy: 984, next: 1240 };
  const SCANS = ["tue", "wed", "thu", "fri", "sat"];
  // [rail, job, writes?]
  const DOTS = [
    ["m-news", "report", false], ...SCANS.map((j) => ["m-news", j, true]), ["m-news", "next", false],
    ["m-ledger", "report", true], ...SCANS.map((j) => ["m-ledger", j, false]), ["m-ledger", "tidy", true], ["m-ledger", "next", true],
    ...SCANS.map((j) => ["m-watch", j, true]),
    ["m-ratings", "report", true], ["m-ratings", "next", true],
    ...["report", "trends", ...SCANS, "tidy", "next"].map((j) => ["m-pause", j, false]),
  ];
  // parts that use memory without a dot of their own
  const EXTRA_RAILS = { ask: ["m-ledger", "m-pause"], ci: ["m-pause"] };

  function drawDots() {
    const g = document.getElementById("dots");
    for (const [rail, job, writes] of DOTS) {
      const c = document.createElementNS(NS, "circle");
      c.setAttribute("cx", X[job]);
      c.setAttribute("cy", RAILS[rail]);
      c.setAttribute("r", rail === "m-pause" ? 6 : 7);
      c.setAttribute("class", `dot ${writes ? "w" : "r"}`);
      c.dataset.rail = rail;
      c.dataset.job = job;
      g.append(c);
    }
  }

  // --- what each part does, and what it did in the week picked ----------------------

  // `since`: the first day the part ran, so an older week says it did not run yet.
  // `offset`: days after the report's Monday that the part runs.
  const WEEK = {
    report: {
      when: "Monday 05:00", offset: 0, title: "The weekly report",
      what: "The main run. The editor reads the goal and memory, picks the week's topics, sends a researcher to each, has every claim checked against its sources, then writes and publishes one cited report. The diagram further down shows the agents inside it.",
      why: "Every other job in the week exists to make this run better or to keep an eye on it.",
      facts: (c) => reportFacts(c.run),
    },
    fill: {
      when: "Monday 07:00, retry 11:00", offset: 0, title: "Fill costs",
      what: "A GitHub job reads the finished run's trace and copies its cost, cost by stage, and run time into this dashboard's data. A run's cost is only known once its trace has ended, so this runs two hours after the report, with a retry at 11:00.",
      why: "The trend check at 12:00 needs these numbers.",
      facts: (c) => {
        const cost = num(c.run?.cost_usd), mins = num(c.run?.duration_minutes);
        if (cost == null && mins == null) return [["Not filled in for this week yet."]];
        return [[cost != null ? `$${cost.toFixed(2)}` : null, cost != null ? " in model calls" : null], [mins != null ? `${Math.round(mins)} minutes` : null, mins != null ? " from start to finish" : null]].filter((f) => f[0]);
      },
    },
    trends: {
      when: "Monday 12:00", offset: 0, title: "Trend check", since: "2026-12-21",
      what: "Reads every report's scores from this dashboard's data and posts to Slack only when a score has been worse for the last three reports than for the ones before. One bad week does not raise an alarm, and it makes no model call.",
      why: "A slow slide passes every single run's checks, so something has to look across weeks.",
      facts: (c) => {
        const s = c.run?.scores || {};
        const out = [];
        if (num(s.source_quality) != null) out.push([pct(s.source_quality), " source quality"]);
        if (num(s.claims_corroborated) != null) out.push([pct(s.claims_corroborated), " of claims backed by a second source or the original"]);
        if (num(s.groundedness) != null) out.push([pct(s.groundedness), " of figures and quotes cited"]);
        if (num(s.citation_integrity) != null) out.push([pct(s.citation_integrity), " citation integrity"]);
        return out.length ? [["This week's scores it compares:"], ...out] : [];
      },
    },
    tue: scanStep(1, "Tuesday 06:00", "Scan and heartbeat", "Searches the past day's news with the same searches as Monday and saves the results for Monday, with no model call. Then one small model call checks the day's stories against the storylines from the latest report. A storyline only counts as moved if a story names the same company, product, bill, or event and adds a fact the watch list does not already have.", "Monday's report covers the whole week, not just one Monday search, and big developments get a note mid-week."),
    wed: scanStep(2, "Wednesday 06:00", "Scan and heartbeat", "The same as Tuesday: save the day's news, then check it against the storylines being watched. The heartbeat can also set its own date to check back on a storyline, such as after a vote or a launch.", "Most days nothing moves, and a quiet day posts nothing."),
    thu: scanStep(3, "Thursday 06:00", "Scan and heartbeat", "The same as Tuesday: save the day's news, then check it against the storylines being watched.", "Each saved day is kept for 14 days."),
    fri: scanStep(4, "Friday 06:00", "Scan and heartbeat", "The same as Tuesday: save the day's news, then check it against the storylines being watched.", "Readers can rate each report too. A thumbs up or down on the Slack post becomes a rating on that run's trace."),
    notes: {
      when: "Friday 09:00", offset: 4, title: "Reader notes", since: "2026-12-18",
      what: "Notes readers leave on this dashboard are public, so none reaches the agent unreviewed. A GitHub job collects new ones on a branch and opens an issue. Only the notes a person merges are added to the end of the editor's instructions, at most 20 of up to 300 characters each.",
      why: "A correction changes how the next report is written, not only that week's score.",
    },
    sat: scanStep(5, "Saturday 06:00", "Last scan of the week", "The last weekday scan and heartbeat. There is no Sunday scan, because Monday's own search already favours weekend stories.", null),
    tidy: {
      when: "Saturday 08:00", offset: 5, title: "Memory tidy", since: "2026-12-19",
      what: "Keeps the last six weeks of the coverage ledger word for word and folds older weeks into one line per storyline, with one model call. Every older line must land in exactly one storyline, or the answer is refused, and the old ledger is backed up first. On the December 2026 ledger it took 125 lines to 70.",
      why: "It also writes run checks, built in code from the last four reports: what the logic check flagged, the claims the verifier could not support, helpers that hit their call limit, and reader ratings. The editor reads them first on Monday.",
    },
    sun: { when: "Sunday", offset: 6, title: "Nothing runs", what: "No jobs on Sunday. Saturday's scan and Monday's own search between them cover the weekend.", why: null },
    next: {
      when: "Next Monday 05:00", offset: 7, title: "The next report",
      what: "The next report starts from everything the week saved: five days of news, a tidied memory with run checks, any merged reader notes, and the site ratings. It tags each topic new or developing against what earlier weeks covered, and drops pure repeats.",
      why: "This is what makes it a persistent agent: each week builds on the last instead of starting again.",
      facts: (c) => {
        const nd = addDays(c.date, 7);
        const nr = data.byDate.get(nd);
        if (!nr) return nd > today ? [[`Due ${long(nd)}.`]] : [["No report that Monday."]];
        if (nr.published === false) return [["No report that Monday. ", nr.held_reason || null]];
        const t = nr.topics || [];
        const dev = t.filter((x) => x.status === "developing").length;
        return [[plural(t.length, "topic", "topics"), ` in the ${short(nd)} report`], [String(dev), " of them developing stories from earlier weeks"]];
      },
    },
    ask: {
      when: "Any time", title: "Asks from Slack", since: "2026-12-21",
      what: "Mention Throughline in its Slack channel with a question and it searches recent news and answers in the thread, in at most 150 words with numbered sources. It reads the storylines in memory, so it can say when the report last covered the story.",
      why: "At most 8 model calls per ask and 5 asks a day, and none while paused. It writes nothing to memory, the report, or this dashboard.",
    },
    ci: {
      when: "Any time", title: "Checks on every change, and the kill switch",
      what: "Every pull request runs a frozen golden week with planted mistakes through the same scorers the live runs use. The build fails if a scorer stops catching its planted mistake or starts flagging the clean report. Changes only reach the deployment through that check, and a merge redeploys.",
      why: "The kill switch is a GitHub button that sets the pause flag. Every job reads it before doing anything.",
    },
    readers: {
      when: "Any time", title: "Reader ratings", since: "2026-12-21",
      what: "A thumbs up or down on a Slack post, or a reply in its thread, becomes a rating on that run's trace, next to the automatic scores. One rating per reader per run.",
      why: "The automatic scores say whether a report is sound. Ratings say whether it was useful, which is what the standing goal asks for.",
    },
    "m-news": {
      when: "Shared memory", title: "Saved news",
      what: "One entry per weekday scan, kept for 14 days. Monday mixes the saved days in with its own search, one item at a time and newest first, and keeps the same number of items it found alone.",
      why: "The report covers the whole week, and the editor's input is no longer than before.",
    },
    "m-ledger": {
      when: "Shared memory", title: "Coverage ledger",
      what: "What the reports have covered, week by week. The editor reads it to tag each topic new or developing and to drop repeats, then adds its own week. The heartbeat and asks read its storylines. The Saturday tidy keeps it short and adds run checks.",
      why: "It is plain text files. On the deployment they live in the platform's store, so nothing is lost between runs.",
    },
    "m-watch": {
      when: "Shared memory", title: "Watch list",
      what: "The storylines the heartbeat is following, with dated notes and any check-back dates. It is shown on the reports page under What we're watching, and starts again after each new report, keeping only items still waiting on a check-back date.",
      why: null,
      facts: () => watchFacts(),
    },
    "m-ratings": {
      when: "Shared memory", title: "Site ratings",
      what: "Each new website in the search results is rated once by kind: official, news, analysis, reference, aggregator, social, or marketing. The rating is kept for later weeks.",
      why: "A claim counts as backed by two sites only if at least one is not an aggregator, social, or marketing site, so two weak sites cannot vouch for each other.",
    },
    "m-pause": {
      when: "Shared memory", title: "Pause flag",
      what: "Every job reads this flag before doing anything. While it is on, runs end at once: no search, no model call, nothing published, and memory left as it was. The Monday run posts one line to Slack so a quiet Monday is explained.",
      why: "If the flag cannot be read, the run goes ahead and logs it. Deleting the schedule and revoking the model key are the stops that do not depend on it.",
    },
  };
  const WEEK_ORDER = ["report", "fill", "trends", "tue", "wed", "thu", "fri", "notes", "sat", "tidy", "sun", "next"];

  function scanStep(offset, when, title, what, why) {
    return { when, offset, title, what, why, since: "2026-12-19", facts: (c) => dayNotes(addDays(c.date, offset)) };
  }

  const RUN = {
    scan: {
      when: "Step 1", title: "Scan",
      what: "Searches the week's AI news with a fixed set of news searches and mixes in what the weekday scans saved. Social posts, profiles, and press-release sites are dropped before any agent reads them.",
      why: null,
    },
    editor: {
      when: "Step 2", title: "The editor picks topics",
      what: "The editor reads the standing goal, the coverage ledger, the run checks, and any reader notes, then groups the scan into 4 to 6 topics. Each is tagged new or developing, and pure repeats of earlier weeks are dropped.",
      why: null,
      facts: (c) => (c.run?.topics || []).map((t) => [t.status === "developing" ? "Developing: " : "New: ", t.name]),
    },
    research: {
      when: "Step 3", title: "Researchers",
      what: "One researcher per topic, all at once, each in its own context. Every search result is saved word for word by code, not retold by the model, so the verifier later checks what was actually found. A topic whose only substance is a reworded press release is skipped.",
      why: "Each researcher is capped at 100 model calls per task. The expensive runs were helpers stuck in a loop, not the price per call.",
      facts: (c) => {
        const s = c.run?.scores || {};
        const out = [];
        if (num(s.topics_kept) != null) out.push([String(s.topics_kept), " topics got through research"]);
        if (num(s.source_count) != null) out.push([String(s.source_count), " sources cited in the report"]);
        if (num(s.search_failures) != null) out.push([String(s.search_failures), " failed searches"]);
        if (num(s.tasks_capped) != null) out.push([String(s.tasks_capped), ` ${s.tasks_capped === 1 ? "helper" : "helpers"} hit the 100-call limit`]);
        return out;
      },
    },
    rater: {
      when: "Alongside step 3", title: "Site rater",
      what: "While the researchers work, every new website in the results is rated once by kind and the rating kept for later weeks. A site with no rating yet gets the benefit of the doubt.",
      why: null,
      facts: (c) => {
        const q = num(c.run?.scores?.source_quality);
        if (q == null) return [];
        return c.date >= "2026-12-21"
          ? [[pct(q), " of the sites cited were not rated weak (aggregator, social, or marketing)"]]
          : [[pct(q), " source quality, measured another way before 21 December"]];
      },
    },
    verifier: {
      when: "Step 4", title: "Verifier",
      what: "Gets a topic's saved sources in one go and grades every claim: the original source, backed by two independent sites, a single source, or unsupported. Single-source claims are left out. A topic with an unsupported claim goes back to its researcher once, and anything still unsupported is dropped.",
      why: "Reading the whole archive in one call took the largest topic from 48 calls and $0.83 to one call and $0.10.",
      facts: (c) => {
        const s = c.run?.scores || {};
        const out = [];
        if (num(s.claims_corroborated) != null) out.push([pct(s.claims_corroborated), " of claims had the original source or a second independent site"]);
        if (num(s.verification_flags) != null) out.push([String(s.verification_flags), ` ${s.verification_flags === 1 ? "topic" : "topics"} sent back for more research`]);
        return out;
      },
    },
    writer: {
      when: "Step 5", title: "The editor writes",
      what: "The editor writes one report from the verified topics, citing every claim by the address of its source.",
      why: null,
      facts: (c) => {
        const s = c.run?.scores || {};
        const out = [];
        if (num(s.topic_count) != null) out.push([String(s.topic_count), " topics in the published report"]);
        if (num(s.groundedness) != null) out.push([pct(s.groundedness), " of figures and quotes carry a citation"]);
        return out;
      },
    },
    checks: {
      when: "Step 6", title: "Logic check and final reviewer",
      what: "Two checks read the whole report. The logic check does the sums on derived figures, looks for sentences that contradict each other, and checks each heading against its section. The final reviewer reads for coherence and style. Either can send it back to the editor.",
      why: null,
      facts: (c) => {
        const s = c.run?.scores || {};
        const out = [];
        if (num(s.final_pass_revisions) != null) out.push([String(s.final_pass_revisions), ` ${s.final_pass_revisions === 1 ? "revision" : "revisions"} before it was approved`]);
        return out;
      },
    },
    publish: {
      when: "Step 7", title: "Publish",
      what: "Code, not the model, numbers the citations 1 to N. Then it posts a summary to Slack with the full report in the thread, publishes it here, adds the week to memory, and scores the run onto its trace.",
      why: "If a key check fails, such as no report or broken citations, it posts an alert instead of a report.",
      facts: (c) => {
        const s = c.run?.scores || {};
        const out = [];
        if (num(s.citation_integrity) != null) out.push([pct(s.citation_integrity), " of citation numbers match a source in the list"]);
        const cost = num(c.run?.cost_usd) ?? num(s.run_cost_usd);
        if (cost != null) out.push([`$${cost.toFixed(2)}`, " in model calls for the whole run"]);
        return out;
      },
    },
  };
  const RUN_ORDER = ["scan", "editor", "research", "rater", "verifier", "writer", "checks", "publish"];

  function reportFacts(run) {
    if (!run) return [];
    if (run.published === false) return [["No report this week. ", run.held_reason || "The run recorded why and published nothing."]];
    const s = run.scores || {};
    const t = run.topics || [];
    const dev = t.filter((x) => x.status === "developing").length;
    const out = [];
    if (t.length) out.push([plural(t.length, "topic", "topics"), dev ? `, ${dev} of them developing stories from earlier weeks` : ", all new this week"]);
    if (num(s.source_count) != null) out.push([String(s.source_count), " sources cited"]);
    const cost = num(run.cost_usd) ?? num(s.run_cost_usd);
    if (cost != null) out.push([`$${cost.toFixed(2)}`, " in model calls"]);
    if (num(run.duration_minutes) != null) out.push([`${Math.round(run.duration_minutes)} minutes`, " from start to finish"]);
    return out;
  }

  // notes the heartbeat posted on one day, from the current watch list
  function dayNotes(iso) {
    if (iso > today) return [["This day has not happened yet."]];
    const w = data.watching;
    if (!w) return [];
    const notes = [];
    for (const item of w.items || []) for (const n of item.notes || []) if (n.date === iso) notes.push({ item, n });
    if (notes.length) return notes.map(({ item, n }) => [`Note on ${item.storyline}`, null, n.text]);
    const updated = (w.updated || "").slice(0, 10);
    if (iso > w.week && iso <= updated) return [["Nothing moved, so no note was posted."]];
    return [["Notes from this day are no longer kept here, because the watch list restarts each week."]];
  }

  function watchFacts() {
    const w = data.watching;
    if (!w || !(w.items || []).length) return [];
    const notes = w.items.reduce((a, i) => a + (i.notes || []).length, 0);
    return [
      [plural(w.items.length, "storyline", "storylines"), ` watched now, from the report of ${short(w.week)}`],
      [plural(notes, "note", "notes"), " posted so far"],
    ];
  }

  // --- rendering ----------------------------------------------------------------------

  function el(tag, cls, text) {
    const n = document.createElement(tag);
    if (cls) n.className = cls;
    if (text != null) n.textContent = text;
    return n;
  }

  function context() {
    return { date: data.date, run: data.files.get(data.date) || data.byDate.get(data.date) };
  }

  function explain(box, part, id, animate = true) {
    const c = context();
    box.replaceChildren();
    const left = el("div");
    let when = part.when;
    if (part.offset != null && c.date) when += `, ${short(addDays(c.date, part.offset))}`;
    left.append(el("p", "when", when), el("h3", null, part.title), el("p", null, part.what));
    if (part.why) left.append(el("p", "why", part.why));
    box.append(left);

    const right = el("div");
    let facts = part.facts ? part.facts(c) : [];
    const start = part.offset != null && c.date ? addDays(c.date, part.offset) : null;
    if (part.since && start && start < part.since) facts = [[`This part started on ${long(part.since)}, so it did not run in this week.`]];
    if (facts.length) {
      right.append(el("p", "facts-h", id.startsWith("m-") ? "Right now" : `In the week of ${short(c.date)}`));
      const ul = el("ul");
      for (const [strong, rest, quote] of facts) {
        const li = el("li");
        li.append(el("strong", null, strong));
        if (rest) li.append(document.createTextNode(rest));
        if (quote) li.append(el("span", "quote", quote));
        ul.append(li);
      }
      right.append(ul);
    } else {
      right.append(el("p", "none", id.startsWith("m-")
        ? "Memory stays inside the deployment, so its contents are not published here."
        : "This part publishes nothing to the dashboard, so there is nothing week-specific to show."));
    }
    box.append(right);
    if (MOTION && animate) { box.classList.remove("swap"); void box.offsetWidth; box.classList.add("swap"); }
  }

  // Keep an explanation box as tall as its tallest step, so the page below it
  // stays still while a diagram plays. Each step is laid out in a hidden copy of
  // the box at the same width; the tallest sets the box's minimum height.
  function steady(box, parts) {
    const probe = box.cloneNode(false);
    probe.removeAttribute("id");
    probe.removeAttribute("aria-live");
    probe.setAttribute("aria-hidden", "true");
    probe.classList.remove("swap");
    probe.style.cssText = `position:absolute;left:0;top:0;visibility:hidden;pointer-events:none;width:${box.offsetWidth}px;min-height:0`;
    box.parentElement.append(probe);
    let tallest = 0;
    for (const id of Object.keys(parts)) {
      explain(probe, parts[id], id, false);
      tallest = Math.max(tallest, Math.ceil(probe.getBoundingClientRect().height));
    }
    probe.remove();
    box.style.minHeight = `${tallest}px`;
  }

  // highlight one part of a diagram and the memory it touches
  function light(svg, id) {
    svg.classList.toggle("focusing", !!id);
    for (const n of svg.querySelectorAll(".node")) n.classList.toggle("on", n.dataset.id === id);
    const rails = new Set(EXTRA_RAILS[id] || []);
    if (id && id.startsWith("m-")) rails.add(id);
    for (const d of svg.querySelectorAll(".dot[data-rail]")) {
      const on = d.dataset.job === id || d.dataset.rail === id;
      d.classList.toggle("on", on);
      if (d.dataset.job === id) rails.add(d.dataset.rail);
    }
    if (id && id.startsWith("m-")) {
      for (const d of svg.querySelectorAll(`.dot[data-rail="${id}"]`)) svg.querySelector(`.node[data-id="${d.dataset.job}"]`)?.classList.add("on");
      svg.querySelector(`.node[data-id="${id}"]`)?.classList.add("on");
    }
    for (const r of svg.querySelectorAll(".rail")) r.classList.toggle("on", rails.has(r.dataset.rail));
    for (const l of svg.querySelectorAll(".loop")) l.classList.toggle("on", l.dataset.for === id);
  }

  // one diagram with its own steps, play button, and explanation
  function player({ svg, box, play, prev, next, step, parts, order, playLabel }) {
    let i = -1, current = null, timer = null;

    // on a narrow screen the diagram scrolls sideways: bring the part into view
    function follow(id) {
      const node = svg.querySelector(`.node[data-id="${id}"]`);
      const sc = svg.parentElement;
      if (!node || sc.scrollWidth <= sc.clientWidth) return;
      const r = node.getBoundingClientRect(), cr = sc.getBoundingClientRect();
      if (r.left >= cr.left && r.right <= cr.right) return;
      sc.scrollTo({ left: sc.scrollLeft + r.left - cr.left - Math.max(0, (cr.width - r.width) / 2), behavior: MOTION ? "smooth" : "auto" });
    }

    function show(id) {
      current = id;
      light(svg, id);
      follow(id);
      explain(box, parts[id], id);
      const k = order.indexOf(id);
      if (k >= 0) i = k;
      step.textContent = k >= 0 ? `Step ${k + 1} of ${order.length}` : "";
    }
    function stop() {
      clearInterval(timer); timer = null;
      play.textContent = playLabel;
    }
    function go(k) {
      i = Math.max(0, Math.min(order.length - 1, k));
      show(order[i]);
    }
    play.addEventListener("click", () => {
      if (timer) return stop();
      if (i >= order.length - 1) i = -1;
      go(i + 1);
      play.textContent = "Pause";
      timer = setInterval(() => {
        if (i >= order.length - 1) return stop();
        go(i + 1);
      }, 5200);
    });
    prev.addEventListener("click", () => { stop(); go(i - 1); });
    next.addEventListener("click", () => { stop(); go(i + 1); });
    for (const n of svg.querySelectorAll(".node")) {
      const pick = () => { stop(); show(n.dataset.id); };
      n.addEventListener("click", pick);
      n.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); pick(); } });
    }
    return {
      refresh: () => current && explain(box, parts[current], current),
      start: (id) => show(id),
      fit: () => steady(box, parts),
    };
  }

  // --- week picker and data -------------------------------------------------------------

  async function load(path) {
    try {
      const r = await fetch(path, { cache: "no-cache" });
      return r.ok ? await r.json() : null;
    } catch { return null; }
  }

  async function pickWeek(date, players) {
    data.date = date;
    if (!data.files.has(date)) data.files.set(date, await load(`data/runs/${date}.json`));
    for (const p of players) { p.refresh(); p.fit(); }
  }

  async function init() {
    drawDots();
    const week = player({
      svg: document.getElementById("w-svg"), box: document.getElementById("w-explain"),
      play: document.getElementById("w-play"), prev: document.getElementById("w-prev"), next: document.getElementById("w-next"),
      step: document.getElementById("w-step"), parts: WEEK, order: WEEK_ORDER, playLabel: "Play the week",
    });
    const run = player({
      svg: document.getElementById("r-svg"), box: document.getElementById("r-explain"),
      play: document.getElementById("r-play"), prev: document.getElementById("r-prev"), next: document.getElementById("r-next"),
      step: document.getElementById("r-step"), parts: RUN, order: RUN_ORDER, playLabel: "Play the run",
    });

    const [index, watching] = await Promise.all([load("data/index.json"), load("data/watching.json")]);
    data.watching = watching;
    // the same rule as the main page: Watching shows only when there is a list
    if ((watching?.items || []).some((i) => i && i.storyline)) document.getElementById("watching-nav").hidden = false;
    // weekly reports only: Monday runs (reruns on other days are left out)
    data.runs = (index?.runs || []).filter((r) => r.date && day(r.date).getUTCDay() === 1);
    for (const r of index?.runs || []) data.byDate.set(r.date, r);
    const pick = document.getElementById("pick");
    for (const r of data.runs) {
      const o = el("option", null, `${short(r.date)}${r.published === false ? " (no report)" : ""}`);
      o.value = r.date;
      pick.append(o);
    }
    // start on the latest week that has finished, so every step has something to show
    const done = data.runs.filter((r) => r.published !== false);
    const latest = done.find((r) => addDays(r.date, 7) <= today) || done[0] || data.runs[0];
    if (latest) {
      pick.value = latest.date;
      await pickWeek(latest.date, []);
    }
    pick.addEventListener("change", () => pickWeek(pick.value, [week, run]));
    week.start("report");
    run.start("editor");

    // size both boxes for the week shown, and again whenever the layout can change
    const fit = () => { week.fit(); run.fit(); };
    fit();
    document.fonts?.ready.then(fit);
    let resized = null;
    window.addEventListener("resize", () => { clearTimeout(resized); resized = setTimeout(fit, 150); });
  }

  init();
}
