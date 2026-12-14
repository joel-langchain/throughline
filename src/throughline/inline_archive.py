"""Hand the citation checker its topic's whole source archive in one message.

The checker used to list the topic's sources folder and read it file by file,
then grep it claim by claim. Each of those is a model call that resends
everything read so far, so a topic cost tens of calls: in the local run of
14 Dec one checker made 83 calls and cost $1.31 of the run's $1.92, and the
checker was 77% to 85% of model cost in production runs.

The archive is small enough to read at once. Over the production runs from
26 Oct to 14 Dec a topic's archive was 3 to 61 files, a median of about 19,000
tokens and at most 83,000, against a 200,000-token context. So this middleware
puts the whole archive into the conversation, right after the editor's task,
and takes the file tools away: the checker grades every claim in one call.

When the archive is too big for that, or the task names no research folder, or
the folder is empty, the request is left alone and the checker reads the files
itself as before.
"""

from __future__ import annotations

import re

from deepagents.backends.utils import file_data_to_string
from langchain.agents.middleware import AgentMiddleware
from langchain_core.messages import HumanMessage

from throughline.quarantine import RESEARCH_ROOT, SOURCES_DIR

# About 100,000 tokens at four characters a token: above the largest archive
# seen (83,000 tokens on 16 Nov), with room left for the prompt and the reply.
MAX_INLINE_CHARS = 400_000

_FOLDER = re.compile(re.escape(RESEARCH_ROOT) + r"/([a-z0-9][a-z0-9-]*)")


def _text(message) -> str:
    content = getattr(message, "content", "")
    if isinstance(content, list):
        return "\n".join(
            block if isinstance(block, str) else block.get("text", "")
            for block in content
            if isinstance(block, (str, dict))
        )
    return str(content)


def _task(request) -> HumanMessage | None:
    """The editor's task: the first human message of the checker's conversation."""
    history = (request.state or {}).get("messages") or request.messages
    return next((m for m in history if isinstance(m, HumanMessage)), None)


def topic_folder(task: HumanMessage | None) -> str | None:
    """The research folder the task names, such as "ai-agents", if any."""
    if task is None:
        return None
    match = _FOLDER.search(_text(task))
    return match.group(1) if match else None


def archive_entries(files: dict, folder: str) -> list[tuple[str, str]]:
    """(path, text) for every file in the topic's sources folder, by path."""
    prefix = f"{RESEARCH_ROOT}/{folder}/{SOURCES_DIR}/"
    entries = []
    for path in sorted(files or {}):
        if not path.startswith(prefix):
            continue
        try:
            entries.append((path, file_data_to_string(files[path])))
        except TypeError:
            continue
    return entries


def archive_message(folder: str, entries: list[tuple[str, str]]) -> HumanMessage:
    parts = [
        f"THE SOURCE ARCHIVE for {RESEARCH_ROOT}/{folder}/{SOURCES_DIR}/: all "
        f"{len(entries)} file(s), complete and verbatim. This is the whole archive "
        "and the only evidence you may use. You have no file tools: grade every "
        "claim from the text below and reply."
    ]
    for path, text in entries:
        parts.append(f"=== FILE {path} ===\n{text}")
    return HumanMessage("\n\n".join(parts))


class InlineArchiveMiddleware(AgentMiddleware):
    """Put the topic's archive in the conversation and drop the file tools."""

    def __init__(self, max_chars: int = MAX_INLINE_CHARS):
        super().__init__()
        self.max_chars = max_chars

    def _prepare(self, request):
        task = _task(request)
        folder = topic_folder(task)
        if folder is None:
            return request
        entries = archive_entries((request.state or {}).get("files"), folder)
        if not entries or sum(len(t) for _, t in entries) > self.max_chars:
            return request
        messages = list(request.messages)
        at = next(
            (i + 1 for i, m in enumerate(messages) if isinstance(m, HumanMessage)),
            0,
        )
        messages.insert(at, archive_message(folder, entries))
        return request.override(messages=messages, tools=[])

    def wrap_model_call(self, request, handler):
        return handler(self._prepare(request))

    async def awrap_model_call(self, request, handler):
        return await handler(self._prepare(request))
