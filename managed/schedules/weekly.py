"""The weekly run: Mondays 05:00 UTC, the same time as the LangSmith Deployment cron.

No ``auto_post``: the run delivers its own Slack summary, thread, and teaser.
"""

from managed_deepagents import define_schedule

schedule = define_schedule(cron="0 5 * * 1", prompt="Build this week's AI-news report.")
