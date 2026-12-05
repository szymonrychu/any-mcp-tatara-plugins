"""research-mindmaps Task 16: the mindmap tools relayed under /agent/v1/mindmap (S-83 917-918
merged the map, node, edge and direction tools)."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from any_mcp.testing import PluginHarness
from any_mcp_tatara_orchestrator import OrchestratorPlugin

OPENAPI = json.loads((Path(__file__).parent / "fixtures" / "orchestrator_openapi.json").read_text())
CONFIG: dict[str, Any] = {
    "base_url": "http://orch.test:8081",
    "token": "tok-for-tests",
    "session": "s-1",
    "agent": "agent-0",
    "slug": "my-hive",
}
# Copied from agents-orchestrator k8s/on_start.py MINDMAP_TOOLS on purpose, so a rename on either
# side fails a test here (the orchestrator's own test_on_start holds the mirror copy).
ALLOW_LIST = [
    "mindmap_map", "mindmap_node", "mindmap_search", "mindmap_traverse", "mindmap_note_put",
    "mindmap_growth_area_update", "mindmap_edge", "mindmap_link", "mindmap_task_nodes",
    "mindmap_direction",
]  # fmt: skip
WRITES = {
    "mindmap_map", "mindmap_node", "mindmap_note_put", "mindmap_growth_area_update",
    "mindmap_edge", "mindmap_link", "mindmap_direction",
}  # fmt: skip
P = "/agent/v1/mindmap"
# Copied from agents-orchestrator api/mindmap.py _ALLOWED (the relay's route surface).
_M, _N, _G, _E, _D = (rf"{p}-[0-9]+" for p in "MNGED")
RELAY_ALLOWED = {
    "GET": re.compile(
        rf"/(?:maps|links|directions|projects|search)|/maps/{_M}(?:|/graph)"
        rf"|/nodes/{_N}(?:|/traverse|/versions|/versions/[0-9]+)"
    ),
    "POST": re.compile(
        rf"/(?:maps|edges|knowledge/notes)|/maps/{_M}/(?:nodes|directions|links)"
        rf"|/nodes/{_N}/(?:growth-areas|links)"
    ),
    "PATCH": re.compile(rf"/maps/{_M}|/nodes/{_N}|/growth-areas/{_G}|/directions/{_D}"),
    "DELETE": re.compile(rf"/edges/{_E}|/links/[0-9]+"),
}
# (tool, arguments, method, path under /agent/v1/mindmap, query, body or None)
CASES: list[tuple[str, dict[str, Any], str, str, dict[str, str], dict[str, Any] | None]] = [
    ("mindmap_map", {"op": "list", "project": "p", "status": "active", "kind": "research"}, "GET",
     "/maps", {"project": "p", "status": "active", "kind": "research"}, None),
    ("mindmap_map", {"op": "get", "key": "M-1", "depth": 3}, "GET", "/maps/M-1/graph",
     {"depth": "3"}, None),
    ("mindmap_map",
     {"op": "create", "project": "p", "slug": "s", "title": "T", "kind": "knowledge",
      "client_key": "ck"},
     "POST", "/maps", {},
     {"project": "p", "slug": "s", "title": "T", "kind": "knowledge", "client_key": "ck"}),
    ("mindmap_map", {"op": "update", "key": "M-1", "version": 2, "status": "archived"}, "PATCH",
     "/maps/M-1", {}, {"version": 2, "status": "archived"}),
    ("mindmap_node", {"op": "get", "key": "N-4"}, "GET", "/nodes/N-4", {}, None),
    ("mindmap_node", {"op": "history", "key": "N-4"}, "GET", "/nodes/N-4/versions", {}, None),
    ("mindmap_node", {"op": "history", "key": "N-4", "version": 2}, "GET",
     "/nodes/N-4/versions/2", {}, None),
    ("mindmap_search", {"q": "pgvector", "scope": "all", "mode": "lexical", "limit": 5}, "GET",
     "/search", {"q": "pgvector", "scope": "all", "mode": "lexical", "limit": "5"}, None),
    ("mindmap_traverse", {"key": "N-4", "depth": 1, "follow": "out", "tree": False}, "GET",
     "/nodes/N-4/traverse", {"depth": "1", "follow": "out", "tree": "false"}, None),
    ("mindmap_node",
     {"op": "create", "key": "M-1", "topic": "t", "notes": "n", "summary": "s",
      "growth_areas": ["g"], "client_key": "ck"},
     "POST", "/maps/M-1/nodes", {},
     {"topic": "t", "notes": "n", "summary": "s", "growth_areas": ["g"], "client_key": "ck"}),
    ("mindmap_node",
     {"op": "update", "key": "N-4", "version": 3, "notes": "x", "summary": "why"}, "PATCH",
     "/nodes/N-4", {}, {"version": 3, "notes": "x", "summary": "why"}),
    ("mindmap_note_put", {"topic": "t", "notes": "n", "summary": "s", "project": "p"}, "POST",
     "/knowledge/notes", {}, {"topic": "t", "notes": "n", "summary": "s", "project": "p"}),
    ("mindmap_growth_area_update", {"key": "N-4", "text": "dig"}, "POST",
     "/nodes/N-4/growth-areas", {}, {"text": "dig"}),
    ("mindmap_growth_area_update",
     {"key": "G-2", "version": 1, "status": "taken", "task_key": "T-9"}, "PATCH",
     "/growth-areas/G-2", {}, {"version": 1, "status": "taken", "task_key": "T-9"}),
    ("mindmap_edge", {"op": "create", "src": "N-1", "dst": "N-2", "kind": "builds_on"}, "POST",
     "/edges", {}, {"src": "N-1", "dst": "N-2", "kind": "builds_on"}),
    ("mindmap_edge", {"op": "delete", "key": "E-3"}, "DELETE", "/edges/E-3", {}, None),
    ("mindmap_link",
     {"action": "add", "target": "M-1", "ref": "T-7", "relation": "researched_by"}, "POST",
     "/maps/M-1/links", {}, {"ref_key": "T-7", "relation": "researched_by"}),
    ("mindmap_link", {"action": "add", "target": "N-1", "ref": "S-2", "note": "n"}, "POST",
     "/nodes/N-1/links", {}, {"ref_key": "S-2", "note": "n"}),
    ("mindmap_link", {"action": "remove", "link_id": 12}, "DELETE", "/links/12", {}, None),
    ("mindmap_task_nodes", {"key": "T-7"}, "GET", "/links", {"key": "T-7"}, None),
    ("mindmap_direction", {"op": "list", "project": "p", "map": "M-1", "status": "open"}, "GET",
     "/directions", {"project": "p", "map": "M-1", "status": "open"}, None),
    ("mindmap_direction",
     {"op": "create", "key": "M-1", "text": "look at X", "node": "N-2", "task": "T-3",
      "growth_areas": ["a"]},
     "POST", "/maps/M-1/directions", {},
     {"text": "look at X", "node": "N-2", "task": "T-3", "growth_areas": ["a"]}),
    ("mindmap_direction",
     {"op": "update", "key": "D-5", "version": 1, "action": "resolve", "resolution": "done"},
     "PATCH", "/directions/D-5", {}, {"version": 1, "action": "resolve", "resolution": "done"}),
]  # fmt: skip


def harness(handler: Any, **extra: Any) -> PluginHarness:
    return PluginHarness(
        OrchestratorPlugin,
        config={**CONFIG, **extra},
        name="orchestrator",
        transport=httpx.MockTransport(handler),
    )


def ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"ok": True})


async def _tools(**extra: Any) -> dict[str, Any]:
    async with harness(ok, **extra) as h:
        return {t["name"]: t for t in await h.list_tools()}


@pytest.mark.parametrize(
    ("tool", "args", "method", "path", "query", "body"),
    CASES,
    ids=[f"{c[0]}-{i}" for i, c in enumerate(CASES)],
)
async def test_each_tool_route_method_body(
    tool: str,
    args: dict[str, Any],
    method: str,
    path: str,
    query: dict[str, str],
    body: dict[str, Any] | None,
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.method == "DELETE":
            return httpx.Response(204)
        return httpx.Response(200, json={"ok": True})

    async with harness(handler) as h:
        res = await h.call(f"orchestrator_{tool}", args)
    assert not res.is_error, res.text
    (request,) = seen
    assert request.method == method
    assert request.url.path == P + path
    assert dict(request.url.params) == query
    assert (json.loads(request.content) if request.content else None) == body
    assert RELAY_ALLOWED[method].fullmatch(path), "the relay would answer 404"
    assert request.headers["authorization"] == "Bearer tok-for-tests"
    assert request.headers["x-orch-session"] == "s-1"


async def test_mindmap_tools_static_and_match_allowlist() -> None:
    # Same list for a leader, a worker and a minimal config: no /meta lookup gates the tools.
    for extra in ({}, {"hive": True, "max_replicas": 3}, {"hive": False}):
        tools = await _tools(**extra)
        found = sorted(n.removeprefix("orchestrator_") for n in tools if "mindmap" in n)
        assert found == sorted(ALLOW_LIST), extra


async def test_mindmap_schemas_closed_and_hints() -> None:
    tools = await _tools()
    for name in ALLOW_LIST:
        tool = tools[f"orchestrator_{name}"]
        assert tool["inputSchema"]["additionalProperties"] is False, name
        ro = tool["annotations"].get("readOnlyHint")
        assert bool(ro) is (name not in WRITES), name


async def test_edge_delete_and_link_remove_answer_204() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(204)

    async with harness(handler) as h:
        a = await h.call("orchestrator_mindmap_edge", {"op": "delete", "key": "E-1"})
        b = await h.call("orchestrator_mindmap_link", {"action": "remove", "link_id": 3})
    assert not a.is_error, a.text
    assert not b.is_error, b.text


async def test_link_add_needs_target_and_ref_and_remove_needs_link_id() -> None:
    called: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called.append(request.url.path)
        return httpx.Response(200, json={})

    async with harness(handler) as h:
        add = await h.call("orchestrator_mindmap_link", {"action": "add", "ref": "T-1"})
        rem = await h.call("orchestrator_mindmap_link", {"action": "remove"})
    assert add.is_error
    assert rem.is_error
    assert called == []


async def test_upstream_error_code_surfaces() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(409, json={"error": {"code": "version_conflict", "message": "stale"}})

    async with harness(handler) as h:
        res = await h.call(
            "orchestrator_mindmap_node", {"op": "update", "key": "N-1", "version": 1}
        )
    assert res.is_error
    assert "version_conflict" in res.text


def test_openapi_fixture_has_mindmap_paths() -> None:
    route = OPENAPI["paths"][f"{P}/{{path}}"]
    assert set(route) == {"get", "post", "patch", "delete"}


_FILE_TOOLS = [
    ("mindmap_node", {"op": "update", "key": "N-4", "version": 3, "summary": "s"}),
    ("mindmap_node", {"op": "create", "key": "M-1", "topic": "t"}),
    ("mindmap_note_put", {"topic": "t", "summary": "s"}),
]


async def _file_call(work: Path, tool: str, args: dict[str, Any]) -> tuple[Any, list[bytes]]:
    sent: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return httpx.Response(200, json={"ok": True})

    async with harness(handler, workdir=str(work)) as h:
        return await h.call(f"orchestrator_{tool}", args), sent


@pytest.mark.parametrize(("tool", "args"), _FILE_TOOLS)
async def test_file_path_is_sent_as_notes(tmp_path: Path, tool: str, args: dict[str, Any]) -> None:
    (tmp_path / "n.md").write_text("# notes\nbody\n", encoding="utf-8")
    result, sent = await _file_call(tmp_path, tool, {**args, "file_path": "n.md"})
    assert not result.is_error
    body = json.loads(sent[0])
    assert body["notes"] == "# notes\nbody\n"
    assert "file_path" not in body


@pytest.mark.parametrize(
    ("bad", "extra"),
    [
        ("/etc/hostname", {}),
        ("../out.md", {}),
        ("link.md", {}),
        ("big.md", {}),
        ("missing.md", {}),
        ("ok.md", {"notes": "n"}),
    ],
    ids=["absolute", "parent", "symlink", "too-big", "missing", "with-notes"],
)
async def test_file_path_refused(tmp_path: Path, bad: str, extra: dict[str, Any]) -> None:
    work = tmp_path / "w"
    work.mkdir()
    (tmp_path / "out.md").write_text("x")
    (work / "link.md").symlink_to(tmp_path / "out.md")
    (work / "big.md").write_text("x" * 65537)
    (work / "ok.md").write_text("x")
    args = {"topic": "t", "summary": "s", "file_path": bad, **extra}
    result, sent = await _file_call(work, "mindmap_note_put", args)
    assert result.is_error
    assert not sent


async def test_file_path_not_read_for_other_ops(tmp_path: Path) -> None:
    args = {"op": "get", "key": "N-1", "file_path": "x.md"}
    result, sent = await _file_call(tmp_path, "mindmap_node", args)
    assert result.is_error
    assert not sent
