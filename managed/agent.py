"""Throughline on LangSmith Managed Agents (beta).

The same agent as ``throughline.agent:agent``, built from the package's own
parts: the editor prompt, the three subagents with their own models and
middleware, the scan tool, the permissions, and the editor middleware, including
the end-of-run step that renumbers citations, delivers to Slack, scores the run
onto its trace, and publishes to the dashboard. The managed runtime owns the
backend, store, and checkpointer, so none is passed here.

Managed Agents keeps only ``/memories/agent/`` across runs, so cross-week memory
moves there. It is set before the package is imported, because the prompt and
permissions are built at import.
"""

import os

os.environ.setdefault("THROUGHLINE_MEMORY_PREFIX", "/memories/agent/")

from managed_deepagents import define_deep_agent  # noqa: E402

from throughline.agent import (  # noqa: E402
    EDITOR_PROMPT,
    citation_verifier,
    editor_permissions,
    final_pass_reviewer,
    logic_check_middleware,
    renumber_citations_middleware,
    reset_run_meter_middleware,
    reset_search_outage_middleware,
    site_ratings_middleware,
    task_failure_guard,
    todays_date_middleware,
    topic_researcher,
)
from throughline.control import kill_switch_middleware  # noqa: E402
from throughline.models import strong_model  # noqa: E402
from throughline.tools import scan_ai_week  # noqa: E402


def agent(runtime):
    # The prompt is passed here, so this is a factory; its name must be a literal.
    return define_deep_agent(
        name="throughline",
        model=strong_model,
        instructions=EDITOR_PROMPT,
        tools=[scan_ai_week],
        subagents=[topic_researcher, citation_verifier, final_pass_reviewer],
        permissions=editor_permissions,
        middleware=[
            kill_switch_middleware,
            reset_search_outage_middleware,
            reset_run_meter_middleware,
            todays_date_middleware,
            logic_check_middleware,
            site_ratings_middleware,
            task_failure_guard,
            renumber_citations_middleware,
        ],
    )
