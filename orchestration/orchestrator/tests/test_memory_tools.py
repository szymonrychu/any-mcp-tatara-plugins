"""T-124 P1: the room memory tool chat_notes (chat skills were removed)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from any_mcp._fastmcp_adapter import ProtocolError
from any_mcp.testing import PluginHarness
from any_mcp_tatara_orchestrator import OrchestratorPlugin
from any_mcp_tatara_orchestrator.memory import MEMORY_MERGED

TOKEN = "tok-for-tests"
CONFIG: dict[str, Any] = {
    "base_url": "http://orch.test:8081",
    "token": TOKEN,
    "session": "s-1",
    "agent": "agent-0",
    "slug": "my-hive",
    "hive": True,
}
UPDATE = {"op": "update", "section": "requests", "body": "x", "expected_version": 1}


def harness(handler: Any) -> PluginHarness:
    return PluginHarness(
        OrchestratorPlugin,
        config=CONFIG,
        name="orchestrator",
        transport=httpx.MockTransport(handler),
    )


async def test_chat_memory_errors_surface_code() -> None:
    errors = [(409, "version_conflict", UPDATE), (409, "room_unbound", {})]

    async def run(status: int, code: str, args: dict[str, Any]) -> None:
        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                status, json={"error": {"code": code, "message": f"refused, token {TOKEN}"}}
            )

        async with harness(handler) as h:
            result = await h.call("orchestrator_chat_notes", args)
            assert result.is_error, code
            assert code in result.text
            assert f"HTTP {status}" in result.text
            assert result.structured is not None
            assert result.structured["error"]["code"] == code
            assert result.structured["error"]["status"] == status
            assert TOKEN not in result.text
            assert TOKEN not in json.dumps(result.structured)

    for status, code, args in errors:
        await run(status, code, args)
    for code in ("section_too_large", "notes_too_large"):
        await run(413, code, UPDATE)


async def test_chat_notes_refuses_unknown_arguments() -> None:
    sent: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={})

    async with harness(record) as h:
        for args in (
            {"room": "!r:x"},
            {**UPDATE, "room": "!r:x"},
            {"section": "other"},
            {**UPDATE, "section": "notes"},
        ):
            result = await h.call("orchestrator_chat_notes", args)
            assert result.is_error, args
            assert not sent, args


async def test_no_chat_skills_tools() -> None:
    """The chat skills feature is removed (T-505): no tool, no route."""
    assert not [m.name for m in MEMORY_MERGED if "skills" in m.name]
    async with harness(lambda request: httpx.Response(200, json={})) as h:
        with pytest.raises(ProtocolError, match="unknown tool"):
            await h.call("orchestrator_chat_skills_list", {})


def _room_notes() -> dict[str, Any]:
    keys = ("preferences", "requests")
    return {
        "room_id": "r1",
        "body": "RENDERED",
        "rule": "RULE",
        "chars": 7,
        "max_chars": 100,
        "section_max_chars": 50,
        "sections": [
            {"key": k, "title": k, "body": f"body-{k}", "version": 3, "chars": 6,
             "inject": True, "updated_at": "2026-12-05T00:00:00Z"}
            for k in keys
        ],
    }  # fmt: skip


_TOTALS = {"room_id": "r1", "chars": 7, "max_chars": 100, "section_max_chars": 50}
_READ = {"key": "requests", "body": "body-requests", "version": 3, "chars": 6}
_WRITTEN = {"key": "requests", "version": 3, "chars": 6, "updated_at": "2026-12-05T00:00:00Z"}


@pytest.mark.parametrize(
    ("args", "section"),
    [
        (UPDATE, _WRITTEN),
        ({**UPDATE, "room_id": "r1"}, _WRITTEN),
        ({"section": "requests"}, _READ),
        ({"section": "requests", "room_id": "r1"}, _READ),
    ],
)
async def test_chat_notes_replies_with_the_touched_section_only(
    args: dict[str, Any], section: dict[str, Any]
) -> None:
    async with harness(lambda request: httpx.Response(200, json=_room_notes())) as h:
        result = await h.call("orchestrator_chat_notes", args)
    assert result.structured == {**_TOTALS, "section": section}


async def test_chat_notes_whole_room_get_is_unchanged() -> None:
    async with harness(lambda request: httpx.Response(200, json=_room_notes())) as h:
        result = await h.call("orchestrator_chat_notes", {})
    assert result.structured == _room_notes()
