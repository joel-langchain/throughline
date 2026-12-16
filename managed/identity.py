"""Who may call this deployment: LangSmith workspace API keys only.

Managed Agents needs an identity declaration before it will run schedules. The
weekly schedule runs as the deployment itself; nobody else starts runs.
"""

from managed_deepagents import auth, define_identity

identity = define_identity(auth=auth.langsmith_api_key())
