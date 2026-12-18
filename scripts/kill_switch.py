"""Pause or resume the weekly run, or show whether it is paused.

Sets the flag the run checks before it does anything (see
``throughline.control``). While it is on, each scheduled run ends at once and
posts one line to Slack. The cron and the deployment are left as they are, so
turning it off is all it takes to resume.

Setup:
    uv sync --group deploy
    export LANGGRAPH_DEPLOYMENT_URL="https://<your-deployment>.us.langgraph.app"
    export LANGSMITH_API_KEY="..."   # a key for the deployment's workspace (Viewer is enough)

Usage:
    uv run python scripts/kill_switch.py status
    uv run python scripts/kill_switch.py on --reason "Away over Christmas"
    uv run python scripts/kill_switch.py off

The same commands run from GitHub: Actions, "Kill switch", Run workflow.
"""

from __future__ import annotations

import argparse
import os

from throughline.control import KEY, NAMESPACE, flag, paused_value


def _client():
    url = os.getenv("LANGGRAPH_DEPLOYMENT_URL")
    if not url:
        raise SystemExit(
            "Set LANGGRAPH_DEPLOYMENT_URL to your deployment's API URL "
            "(and LANGSMITH_API_KEY) before running this script."
        )
    try:
        from langgraph_sdk import get_sync_client
    except ImportError as exc:  # pragma: no cover - guidance path
        raise SystemExit("langgraph-sdk is not installed. Run: uv sync --group deploy") from exc
    return get_sync_client(url=url, api_key=os.getenv("LANGSMITH_API_KEY"))


def _current(client) -> dict | None:
    try:
        item = client.store.get_item(list(NAMESPACE), key=KEY)
    except Exception as exc:  # noqa: BLE001 - a missing item can raise 404
        if "404" in str(exc) or "not found" in str(exc).lower():
            return None
        raise
    if not item:
        return None
    return item.get("value") if isinstance(item, dict) else getattr(item, "value", None)


def describe(value: dict | None) -> str:
    """One line for the log: paused or running, since when, and why."""
    if not paused_value(value):
        since = f" (resumed {value['since']})" if value and value.get("since") else ""
        return f"Running: the next scheduled run goes ahead{since}."
    line = f"Paused since {value.get('since', 'an unknown time')}: scheduled runs end at once"
    if value.get("reason"):
        line += f". Reason: {value['reason']}"
    return line + "."


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("action", choices=["on", "off", "status"])
    parser.add_argument("--reason", default="", help="Why it is paused, shown by status.")
    args = parser.parse_args(argv)

    client = _client()
    if args.action == "status":
        print(describe(_current(client)))
        return
    client.store.put_item(list(NAMESPACE), key=KEY, value=flag(args.action == "on", args.reason))
    print(describe(_current(client)))


if __name__ == "__main__":
    main()
