"""orchestrator_artifact put reads one .html file of the workdir and sends its content."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from any_mcp.testing import PluginHarness
from any_mcp_tatara_orchestrator import OrchestratorPlugin

HTML = "<!doctype html><title>t</title><p>hi</p>\n"


def harness(workdir: Path, seen: list[tuple[str, str, Any]]) -> PluginHarness:
    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, body))
        return httpx.Response(200, json={"name": "board", "version": 3})

    return PluginHarness(
        OrchestratorPlugin,
        config={
            "base_url": "http://orch.test:8081",
            "token": "tok-for-tests",
            "session": "s-1",
            "agent": "agent-0",
            "slug": "my-hive",
            "workdir": str(workdir),
        },
        name="orchestrator",
        transport=httpx.MockTransport(handler),
    )


async def test_put_sends_the_file_content(tmp_path: Path) -> None:
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "board.html").write_text(HTML)
    seen: list[tuple[str, str, Any]] = []
    async with harness(tmp_path, seen) as h:
        result = await h.call(
            "orchestrator_artifact", {"action": "put", "name": "board", "path": "out/board.html"}
        )
    assert not result.is_error, result.text
    assert seen == [("PUT", "/agent/v1/artifacts/board", {"html": HTML})]
    assert json.loads(result.text) == {"name": "board", "version": 3}


@pytest.mark.parametrize("path", ["../outside.html", "/etc/hostname.html", "notes.txt"])
async def test_put_refuses_other_paths(tmp_path: Path, path: str) -> None:
    (tmp_path / "notes.txt").write_text(HTML)
    seen: list[tuple[str, str, Any]] = []
    async with harness(tmp_path, seen) as h:
        result = await h.call(
            "orchestrator_artifact", {"action": "put", "name": "board", "path": path}
        )
    assert result.is_error
    assert seen == []


@pytest.mark.parametrize(("length", "accepted"), [(63, True), (64, False)])
async def test_put_name_length_matches_the_orchestrator(
    tmp_path: Path, length: int, accepted: bool
) -> None:
    (tmp_path / "board.html").write_text(HTML)
    name = "a" * length
    seen: list[tuple[str, str, Any]] = []
    async with harness(tmp_path, seen) as h:
        result = await h.call(
            "orchestrator_artifact", {"action": "put", "name": name, "path": "board.html"}
        )
    assert result.is_error is (not accepted), result.text
    assert len(seen) == (1 if accepted else 0)
