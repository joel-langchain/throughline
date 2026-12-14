"""Learned site ratings: what kind of site each source is, rated once and kept.

The verifier marks a claim CORROBORATED when two archived sources state it. Most
of a week's search results come from sites on no list (about 88% from 16 Nov to
14 Dec 2026), and 38 of 62 CORROBORATED claims in those weeks rested only on such
sites. Some pairs were a social post and a vendor blog, or two sites rewriting
the same story. Two weak sites agreeing is one claim repeated, not corroboration.

So each site is rated once by kind, and the rating is kept across weeks:

- A model rates every new site the moment a search returns it, in the
  background, from its domain and the titles it was found with. A run never
  waits for it while researchers are still working.
- Ratings live in the LangGraph store (one item, read at the start of a run,
  written at the end), or in a local JSON file when there is no store.
- ``sources.toml`` overrides the model: an ``allow`` domain is never weak, and
  ``[site_ratings]`` pins a kind for a domain.
- When the verifier returns, a CORROBORATED claim needs two different sites, at
  least one not weak. Otherwise it becomes SINGLE_SOURCE and is left out of the
  report, with no more research. A site with no rating yet is given the benefit
  of the doubt.

Cost is capped: at most ``max_new_per_run`` new sites are rated in one run (each
search's new sites go in one call). Sites past the cap wait for next week.
"""

from __future__ import annotations

import asyncio
import json
import os
import threading
from concurrent.futures import Future, wait
from datetime import date
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from langchain_core.runnables.config import ContextThreadPoolExecutor
from pydantic import BaseModel, Field

from throughline.config import (
    REPUTABLE_DOMAINS,
    SITE_KIND_OVERRIDES,
    SITE_RATINGS_MAX_NEW,
)

Kind = Literal[
    "official",
    "news",
    "analysis",
    "reference",
    "aggregator",
    "social",
    "marketing",
    "unknown",
]
# Kinds that cannot corroborate each other. "unknown" is not among them.
WEAK: frozenset[str] = frozenset({"aggregator", "social", "marketing"})
# What an allow-list domain counts as when it has no pinned kind.
LISTED = "listed"

NAMESPACE = ("throughline", "site_ratings")
KEY = "ratings"
LOCAL_FILE = Path(
    os.environ.get(
        "THROUGHLINE_SITE_RATINGS",
        Path(__file__).resolve().parents[2] / "site-ratings.json",
    )
)
# How long the verifier's result waits for ratings still in flight. Sites are
# rated while researchers work, so this is normally no wait at all.
WAIT_SECONDS = 20.0
# Titles shown to the rater per site, and the most sites in one call.
_TITLES_PER_SITE = 2
_BATCH = 40

# Second-level labels under which a country domain registers names
# (bbc.co.uk, abc.net.au). Enough for the sources this project sees.
_SECOND_LEVEL = frozenset({"co", "com", "net", "org", "gov", "ac", "edu", "ne", "or"})
# Hosting platforms where each subdomain is its own author, so the full host is
# the site: two different newsletters on one platform are two sites.
_HOSTED = frozenset(
    {
        "substack.com",
        "medium.com",
        "github.io",
        "blogspot.com",
        "wordpress.com",
        "beehiiv.com",
    }
)


def site(url_or_host: str) -> str:
    """The registrable domain of a URL or host: news.example.co.uk -> example.co.uk."""
    text = (url_or_host or "").strip().lower()
    host = urlparse(text).netloc if "//" in text else text.split("/")[0]
    host = host.split("@")[-1].split(":")[0].strip(".")
    labels = [x for x in host.split(".") if x]
    if len(labels) <= 2:
        return ".".join(labels)
    if ".".join(labels[-2:]) in _HOSTED:
        return ".".join(labels[-3:])
    if len(labels[-1]) == 2 and labels[-2] in _SECOND_LEVEL:
        return ".".join(labels[-3:])
    return ".".join(labels[-2:])


def _listed(name: str) -> bool:
    return any(name == d or name.endswith("." + d) for d in REPUTABLE_DOMAINS)


# --- the rater ----------------------------------------------------------------


class SiteRating(BaseModel):
    site: str = Field(description="The site exactly as given.")
    kind: Kind


class SiteRatings(BaseModel):
    ratings: list[SiteRating] = Field(
        description="One entry per site, in the order given."
    )


RATER_PROMPT = """You sort websites by what kind of source they are for news about AI \
and technology. For each site you get its domain and up to two article titles it \
was found with. Give each site ONE kind:

- official: an organisation's own site, speaking for itself. A company, government \
body, regulator, court, university, research lab, standards body, or paper \
repository (arxiv.org, for example).
- news: a publication with its own reporters and editors that does original \
reporting. Trade press and local newspapers, TV, and radio stations count.
- analysis: a writer, newsletter, or firm publishing its own analysis under its \
own name. A named person's own blog or newsletter (on its own domain or a \
hosting platform), law firm client alerts, consultancy and bank research, and \
investor reports count.
- reference: an encyclopedia, documentation, dataset, rankings, or market data site.
- aggregator: a site that mostly rewrites or republishes others' reporting. Link \
roundups, rewrite farms, AI-written news sites, quote and listing pages.
- social: a platform where anyone can post. Social networks, forums, video sites, \
and open blogging platforms that publish anyone (towardsai.net, for example).
- marketing: a vendor's blog writing about the market or about others to sell its \
own product, a PR or content agency, sponsored content, or SEO pages. A company \
announcing its own news is official, not marketing.
- unknown: you cannot tell from the domain and titles.

Judge the site, not one article. Use what you know about well-known sites. When \
unsure between two kinds, pick the less weak one (news over aggregator, analysis \
over marketing) or unknown."""


def _rater():
    """The editor's model, not the workers' Haiku. On the five weeks to 14 Dec 2026,
    two Haiku passes over the same 486 sites called real outlets (a TV station,
    trade press) aggregators and changed many labels between passes. Sonnet
    changed 11 of 486 between passes. A site is rated once, so the dearer model
    costs about $0.18 for those 486 and little after.
    """
    from throughline.models import strong_model as model

    return model.with_structured_output(SiteRatings, method="json_schema").with_config(
        run_name="site-rating"
    )


# Tests swap this for a fake rater.
_rater_factory = _rater


def rate(examples: dict[str, list[str]], rater=None) -> dict[str, str]:
    """Rate sites from their example titles. Sites the model skips stay unrated."""
    if not examples:
        return {}
    lines = []
    for name, titles in examples.items():
        shown = " | ".join(
            t.strip()[:120] for t in titles[:_TITLES_PER_SITE] if t.strip()
        )
        lines.append(f"- {name}" + (f": {shown}" if shown else ""))
    result = (rater or _rater_factory()).invoke(
        [("system", RATER_PROMPT), ("user", "\n".join(lines))]
    )
    asked = set(examples)
    return {
        r.site.strip().lower(): r.kind
        for r in result.ratings
        if r.site.strip().lower() in asked
    }


# --- the per-run registry -----------------------------------------------------

_lock = threading.Lock()
_executor = ContextThreadPoolExecutor(max_workers=4, thread_name_prefix="site-rating")
_known: dict[str, str] = {}  # read from the store at the start of the run
_new: dict[str, str] = {}  # rated during this run
_asked: set[str] = set()  # sent to the rater this run (rated or not)
_pending: list[Future] = []


def _rate_in_background(examples: dict[str, list[str]]) -> None:
    try:
        rated = rate(examples)
    except Exception as exc:  # a failed rating must never fail a search
        print(f"[site-ratings] rating failed, sites left unrated: {exc}", flush=True)
        return
    with _lock:
        _new.update(rated)


def start_run(known: dict[str, str] | None) -> None:
    """Begin a run with the ratings kept from earlier weeks."""
    with _lock:
        _known.clear()
        _known.update(known or {})
        _new.clear()
        _asked.clear()
        _pending.clear()


def observe(results: list[dict]) -> Future | None:
    """Queue every new site in one search's results for rating. Never blocks."""
    examples: dict[str, list[str]] = {}
    for item in results or []:
        name = site(str(item.get("url") or ""))
        if not name or name in SITE_KIND_OVERRIDES or _listed(name):
            continue
        examples.setdefault(name, []).append(str(item.get("title") or ""))
    with _lock:
        fresh = {
            n: t for n, t in examples.items() if n not in _known and n not in _asked
        }
        room = max(0, SITE_RATINGS_MAX_NEW - len(_asked))
        fresh = dict(list(fresh.items())[:room])
        if not fresh:
            return None
        _asked.update(fresh)
    batches = [
        dict(list(fresh.items())[i : i + _BATCH]) for i in range(0, len(fresh), _BATCH)
    ]
    futures = [_executor.submit(_rate_in_background, b) for b in batches]
    with _lock:
        _pending.extend(futures)
    return futures[-1]


def _in_flight() -> list[Future]:
    with _lock:
        return [f for f in _pending if not f.done()]


def settle(timeout: float = WAIT_SECONDS) -> None:
    """Wait, at most `timeout` seconds, for ratings still in flight."""
    running = _in_flight()
    if running:
        _, late = wait(running, timeout=timeout)
        if late:
            print(
                f"[site-ratings] {len(late)} rating calls still running, sites unrated",
                flush=True,
            )


async def asettle(timeout: float = WAIT_SECONDS) -> None:
    running = _in_flight()
    if running:
        _, late = await asyncio.wait(
            {asyncio.wrap_future(f) for f in running}, timeout=timeout
        )
        if late:
            print(
                f"[site-ratings] {len(late)} rating calls still running, sites unrated",
                flush=True,
            )


def kind_of(url_or_site: str) -> str | None:
    """A site's kind: the pinned override, then the allow list, then its rating."""
    name = site(url_or_site)
    if name in SITE_KIND_OVERRIDES:
        return SITE_KIND_OVERRIDES[name]
    if _listed(name):
        return LISTED
    with _lock:
        return _new.get(name) or _known.get(name)


def new_ratings() -> dict[str, str]:
    with _lock:
        return dict(_new)


# --- the rule -----------------------------------------------------------------


def weak_corroboration(sources: list[dict]) -> str | None:
    """Why a CORROBORATED claim's sources do not corroborate it, or None if they do."""
    sites = {site(str(s.get("url") or "")) for s in sources or []} - {""}
    if len(sites) < 2:
        return "only one site"
    kinds = {name: kind_of(name) for name in sites}
    if all(k in WEAK for k in kinds.values()):
        named = ", ".join(f"{n} ({k})" for n, k in sorted(kinds.items()))
        return (
            f"no source is more than {', '.join(sorted(set(kinds.values())))}: {named}"
        )
    return None


def downgrade(verification: dict) -> int:
    """Apply the rule to one VerificationResult, in place. Returns claims downgraded."""
    changed = 0
    for claim in verification.get("claims") or []:
        if claim.get("support") != "CORROBORATED":
            continue
        reason = weak_corroboration(claim.get("sources") or [])
        if reason:
            claim["support"] = "SINGLE_SOURCE"
            claim["note"] = f"Downgraded from CORROBORATED: {reason}. " + str(
                claim.get("note") or ""
            )
            changed += 1
    return changed


# --- keeping ratings across weeks ---------------------------------------------
# One store item holds every rating: read once at the start of a run, written
# once at the end. Locally, with no store, a JSON file does the same. A failure
# either way costs ratings, never the run.


def _sites(value: dict | None) -> dict[str, str]:
    return dict((value or {}).get("sites", {}))


def _value(kept: dict[str, str], added: dict[str, str]) -> dict:
    sites = {**kept, **added}
    return {"sites": dict(sorted(sites.items())), "updated": date.today().isoformat()}


def _read_file() -> dict[str, str]:
    if LOCAL_FILE.is_file():
        return _sites(json.loads(LOCAL_FILE.read_text(encoding="utf-8")))
    return {}


def _write_file(value: dict) -> None:
    LOCAL_FILE.write_text(json.dumps(value, indent=1) + "\n", encoding="utf-8")


def load(store=None) -> dict[str, str]:
    """Ratings kept from earlier weeks: the store's item, else the local file."""
    try:
        if store is None:
            return _read_file()
        item = store.get(NAMESPACE, KEY)
        return _sites(item.value) if item else {}
    except Exception as exc:
        print(f"[site-ratings] could not read kept ratings: {exc}", flush=True)
        return {}


async def aload(store=None) -> dict[str, str]:
    if store is None:
        return load(None)
    try:
        item = await store.aget(NAMESPACE, KEY)
        return _sites(item.value) if item else {}
    except Exception as exc:
        print(f"[site-ratings] could not read kept ratings: {exc}", flush=True)
        return {}


def save(store=None) -> int:
    """Add this run's ratings to the kept ones. Returns how many were added."""
    added = new_ratings()
    if not added:
        return 0
    try:
        if store is None:
            _write_file(_value(_read_file(), added))
        else:
            item = store.get(NAMESPACE, KEY)
            store.put(NAMESPACE, KEY, _value(_sites(item.value) if item else {}, added))
    except Exception as exc:
        print(f"[site-ratings] could not keep this run's ratings: {exc}", flush=True)
        return 0
    return len(added)


async def asave(store=None) -> int:
    if store is None:
        return save(None)
    added = new_ratings()
    if not added:
        return 0
    try:
        item = await store.aget(NAMESPACE, KEY)
        await store.aput(
            NAMESPACE, KEY, _value(_sites(item.value) if item else {}, added)
        )
    except Exception as exc:
        print(f"[site-ratings] could not keep this run's ratings: {exc}", flush=True)
        return 0
    return len(added)
