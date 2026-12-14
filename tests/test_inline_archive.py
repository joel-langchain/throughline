"""The citation checker gets its topic's whole archive in one message."""

from __future__ import annotations

from deepagents.backends.utils import create_file_data
from langchain.agents.middleware.types import ModelRequest
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool

from throughline import agent
from throughline.inline_archive import (
    InlineArchiveMiddleware,
    archive_entries,
    topic_folder,
)


@tool
def grep(pattern: str) -> str:
    """Search files."""
    return ""


class _Model:
    """Enough of a chat model for ModelRequest; never called."""

    def bind_tools(self, *args, **kwargs):  # pragma: no cover
        return self


TASK = "Check the topic 'AI agents'. Research folder: /research/ai-agents/. Summary: ..."
FILES = {
    "/research/ai-agents/sources/b.md": create_file_data("second search"),
    "/research/ai-agents/sources/a.md": create_file_data("first search"),
    "/research/ai-agents/failed-searches/c.md": create_file_data("a failed search"),
    "/research/other-topic/sources/d.md": create_file_data("another topic"),
}


def _request(files=FILES, task=TASK, messages=None) -> ModelRequest:
    messages = messages or [HumanMessage(content=task)]
    return ModelRequest(
        model=_Model(),
        messages=messages,
        tools=[grep],
        state={"messages": messages, "files": files},
    )


def test_the_folder_comes_from_the_editors_task() -> None:
    assert topic_folder(HumanMessage(content=TASK)) == "ai-agents"
    assert topic_folder(HumanMessage(content="no folder here")) is None
    assert topic_folder(None) is None


def test_only_the_topics_sources_are_included_in_path_order() -> None:
    entries = archive_entries(FILES, "ai-agents")
    assert [p for p, _ in entries] == [
        "/research/ai-agents/sources/a.md",
        "/research/ai-agents/sources/b.md",
    ]
    assert [t for _, t in entries] == ["first search", "second search"]


def test_old_list_of_lines_files_are_read_too() -> None:
    files = {"/research/ai-agents/sources/a.md": {"content": ["line one", "line two"]}}
    assert archive_entries(files, "ai-agents") == [
        ("/research/ai-agents/sources/a.md", "line one\nline two")
    ]


def test_the_archive_follows_the_task_and_the_tools_are_removed() -> None:
    prepared = InlineArchiveMiddleware()._prepare(_request())
    assert prepared.tools == []
    assert prepared.messages[0].content == TASK
    archive = prepared.messages[1].content
    assert "all 2 file(s)" in archive
    assert archive.index("first search") < archive.index("second search")
    assert "a failed search" not in archive
    assert "another topic" not in archive


def test_the_archive_stays_after_the_task_on_later_calls() -> None:
    later = [HumanMessage(content=TASK), AIMessage(content="thinking")]
    prepared = InlineArchiveMiddleware()._prepare(_request(messages=later))
    assert [type(m).__name__ for m in prepared.messages] == [
        "HumanMessage",
        "HumanMessage",
        "AIMessage",
    ]


def test_an_archive_too_big_to_inline_is_left_for_the_file_tools() -> None:
    request = _request()
    assert InlineArchiveMiddleware(max_chars=10)._prepare(request) is request


def test_no_folder_or_an_empty_folder_leaves_the_request_alone() -> None:
    no_folder = _request(task="Check this topic.")
    assert InlineArchiveMiddleware()._prepare(no_folder) is no_folder
    empty = _request(files={})
    assert InlineArchiveMiddleware()._prepare(empty) is empty


def test_the_checker_runs_with_the_middleware() -> None:
    middleware = agent.citation_verifier["middleware"]
    assert any(isinstance(m, InlineArchiveMiddleware) for m in middleware)
