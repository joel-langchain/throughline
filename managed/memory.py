"""Cross-week memory: the agent layer only, mounted at /memories/agent/.

Throughline keeps its coverage ledger and this week's record there (see
THROUGHLINE_MEMORY_PREFIX in agent.py). Every run shares it; there are no
per-user or per-assistant layers.
"""

from managed_deepagents import MemoryLayer, define_memory

memory = define_memory(agent=MemoryLayer())
