"""PL1: declarative admin rows pinned to the orchestrator OpenAPI."""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from any_mcp.context import PluginContext
from any_mcp.response import DEFAULT_BUDGET_CHARS
from any_mcp.testing import PluginHarness
from any_mcp_tatara_orchestrator import OrchestratorPlugin
from any_mcp_tatara_orchestrator.admin import (
    _PATCH_SPEC,
    _PATCH_SPEC_SESSION,
    ADMIN_MERGED,
    ADMIN_TOOLS,
    fit_events,
    fit_sessions,
    summarize_sessions,
)
from any_mcp_tatara_orchestrator.fit import measure

OPENAPI = json.loads((Path(__file__).parent / "fixtures" / "orchestrator_openapi.json").read_text())
CONFIG: dict[str, Any] = {
    "base_url": "http://orch.test:8081",
    "token": "tok-for-tests",
    "session": "s-1",
    "agent": "agent-0",
    "slug": "my-hive",
}
EXPECTED = {
    "preset_get", "preset_create", "preset_patch", "preset_delete", "preset_copy",
    "session_get", "session_patch", "session_create", "session_discard", "history_search",
    "leadership_withdraw", "vault_list", "preset_manageable_request", "sessions_admin_list",
    "session_events", "session_message_cancel", "spec_delete", "volume_save", "volume_create",
    "backups_copy", "session_usage",
}  # fmt: skip
READ_ROWS = {
    "sessions_admin_list": (
        "GET",
        "/agent/v1/admin/sessions",
        ("label", "project", "superleaders", "session_slug"),
    ),
    "session_events": (
        "GET",
        "/agent/v1/admin/sessions/{}/events",
        ("before_id", "after_id", "limit", "agent_id", "types"),
    ),
}  # fmt: skip


def norm(path: str) -> str:
    return re.sub(r"\{[^}]*\}", "{}", path)


def harness(handler: Any) -> PluginHarness:
    return PluginHarness(
        OrchestratorPlugin,
        config=CONFIG,
        name="orchestrator",
        transport=httpx.MockTransport(handler),
    )


def ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"ok": True})


async def specs() -> list[Any]:
    plugin = OrchestratorPlugin()
    plugin.ctx = PluginContext(
        name="orchestrator",
        namespace="orchestrator",
        config=OrchestratorPlugin.Config.model_validate(CONFIG),
        http=httpx.AsyncClient(transport=httpx.MockTransport(ok)),
        log=logging.getLogger("test"),
        response_budget_chars=40000,
        config_dir=None,
    )
    await plugin.setup()
    return list(await plugin.load_tools())


def test_admin_tool_names_are_the_planned_set() -> None:
    assert {r.name for r in ADMIN_TOOLS} == EXPECTED


async def test_every_http_row_exists_in_the_orchestrator_openapi() -> None:
    known = {(m.upper(), norm(p)) for p, ms in OPENAPI["paths"].items() for m in ms}
    # The task tools are pinned by test_orchestrator_plugin.py: the fixture predates the relay.
    rows = [s for s in await specs() if s.http is not None and s.name in EXPECTED]
    assert len(rows) >= len(EXPECTED)
    for s in rows:
        assert s.http is not None
        assert (s.http.method, norm(s.http.path)) in known, (s.name, s.http.method, s.http.path)


async def test_project_chat_rows_exist_in_the_orchestrator_openapi() -> None:
    known = {(m.upper(), norm(p)) for p, ms in OPENAPI["paths"].items() for m in ms}
    by_name = {s.name: s for s in await specs()}
    for name in ("project_chat_read",):
        http = by_name[name].http
        assert http is not None
        assert (http.method, norm(http.path)) in known, name


def test_preset_manageable_request_row() -> None:
    rows = rows_by_name()
    row = rows["preset_manageable_request"]
    assert (row.method, row.path) == ("POST", "/admin/presets/{ref}/manageable")
    assert row.schema["required"] == ["ref", "reason"]
    assert set(row.schema["properties"]) == {"ref", "reason", "client_key"}
    assert row.schema["properties"]["reason"]["maxLength"] == 4000
    assert row.schema["properties"]["client_key"]["maxLength"] == 200
    manageable = rows["preset_patch"].schema["properties"]["superleader_manageable"]
    assert "preset_manageable_request" in manageable["description"]


async def test_preset_manageable_request_calls_its_route() -> None:
    seen: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, json.loads(request.content)))
        return httpx.Response(202, json={"id": 1, "kind": "preset_manageable"})

    body = {"reason": "T-489", "client_key": "k"}
    async with harness(handler) as h:
        res = await h.call("preset_manageable_request", {"ref": "web", **body})
    assert not res.is_error, res.text
    assert seen == [("POST", "/agent/v1/admin/presets/web/manageable", body)]


async def test_session_create_takes_a_project() -> None:
    row = rows_by_name()["session_create"]
    assert row.schema["properties"]["project"]["type"] == ["string", "null"]
    seen: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(201, json={"slug": "s"})

    async with harness(handler) as h:
        res = await h.call("session_create", {"preset_id": "web", "project": "spellslinger"})
    assert not res.is_error, res.text
    assert seen == [{"preset_id": "web", "project": "spellslinger"}]


async def test_session_create_forwards_spec_key_only_when_given() -> None:
    seen: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(201, json={"slug": "s"})

    async with harness(handler) as h:
        res = await h.call("session_create", {"preset_id": "web", "spec_key": "S-251"})
        assert not res.is_error, res.text
        res = await h.call("session_create", {"preset_id": "web"})
        assert not res.is_error, res.text
    assert seen == [{"preset_id": "web", "spec_key": "S-251"}, {"preset_id": "web"}]


async def test_preset_rows_take_a_project_to_move_a_preset() -> None:
    rows = rows_by_name()
    for name, method in (("preset_patch", "PATCH"),):
        row = rows[name]
        assert row.method == method and row.path == "/admin/presets/{ref}"
        assert row.schema["properties"]["project"]["type"] == "string"
        assert "project" not in row.schema["required"]
    desc = rows["preset_patch"].description
    for word in ("project", "unknown_project", "vault_label_mismatch", "project_archived"):
        assert word in desc
    assert "privileged_preset_move" not in desc


async def test_vault_rows_are_pinned_to_the_orchestrator_openapi() -> None:
    known = {(m.upper(), norm(p)) for p, ms in OPENAPI["paths"].items() for m in ms}
    want = {
        "vault_list": ("GET", "/agent/v1/admin/vault"),
    }
    by_name = {s.name: s for s in await specs()}
    for name, route in want.items():
        http = by_name[name].http
        assert http is not None and by_name[name].handler is None, name
        assert (http.method, norm(http.path)) == route and route in known, name


async def test_secret_set_is_gone() -> None:
    names = {s.name for s in await specs()}
    assert "secret_set" not in names
    assert not any("/secrets/" in s.http.path for s in await specs() if s.http is not None)
    assert not any("/secrets/" in p for p in OPENAPI["paths"])


def test_every_admin_row_has_a_description_and_a_closed_schema() -> None:
    for r in ADMIN_TOOLS:
        assert r.description.strip(), r.name
        assert r.schema["type"] == "object" and r.schema["additionalProperties"] is False, r.name
        for token in re.findall(r"\{([^}]+)\}", r.path):
            assert token in r.schema["properties"], (r.name, token)
            assert token in r.schema.get("required", []), (r.name, token)
        for q in r.query:
            assert q in r.schema["properties"], (r.name, q)


async def test_no_row_takes_a_secret_value_from_the_model() -> None:
    for r in ADMIN_TOOLS:
        assert "password" not in r.schema["properties"], r.name
        if "preset" in r.name:
            assert "value" not in r.schema["properties"], r.name


async def test_rows_call_their_routes() -> None:
    seen: list[tuple[str, str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, request.url.query.decode(), body))
        return httpx.Response(200, json={"ok": True})

    calls = [
        ("preset_get", {"ref": "web"}, ("GET", "/agent/v1/admin/presets/web", "", None)),
        (
            "preset_create",
            {"name": "web", "spec": {"image": "x"}},
            ("POST", "/agent/v1/admin/presets", "", {"name": "web", "spec": {"image": "x"}}),
        ),
        (
            "preset_patch",
            {"ref": "web", "spec": {"usage_quota": {"five_hour_pct": 80}}},
            (
                "PATCH",
                "/agent/v1/admin/presets/web",
                "",
                {"spec": {"usage_quota": {"five_hour_pct": 80}}},
            ),
        ),
        (
            "preset_patch",
            {"ref": "web", "project": "acme"},
            ("PATCH", "/agent/v1/admin/presets/web", "", {"project": "acme"}),
        ),
        (
            "session_patch",
            {"slug": "s", "spec": {"inactivity": {"close_seconds": 3600}, "labels": None}},
            (
                "PATCH",
                "/agent/v1/admin/sessions/s",
                "",
                {"spec": {"inactivity": {"close_seconds": 3600}, "labels": None}},
            ),
        ),
        (
            "leadership_withdraw",
            {"slug": "s", "request_id": 7},
            ("POST", "/agent/v1/admin/sessions/s/leadership/withdraw", "", {"request_id": 7}),
        ),
        (
            "leadership_withdraw",
            {"slug": "s"},
            ("POST", "/agent/v1/admin/sessions/s/leadership/withdraw", "", {}),
        ),
        ("vault_list", {}, ("GET", "/agent/v1/admin/vault", "", None)),
        ("vault_list", {"q": "gh"}, ("GET", "/agent/v1/admin/vault", "q=gh", None)),
    ]
    async with harness(handler) as h:
        for name, args, want in calls:
            seen.clear()
            res = await h.call(name, args)
            assert not res.is_error, (name, res.text)
            assert seen == [want], name


async def test_chat_room_settings_rejects_too_many_aliases() -> None:
    seen: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    async with harness(handler) as h:
        res = await h.call(
            "chat_connector",
            {
                "action": "settings",
                "room_id": "!r:x",
                "agent_aliases": [f"a{i}" for i in range(11)],
            },
        )
        assert res.is_error
    assert seen == []


async def test_unknown_field_is_rejected() -> None:
    seen: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    async with harness(handler) as h:
        res = await h.call("preset_create", {"name": "a", "spec": {}, "password": "x"})
        assert res.is_error
    assert seen == []


def rows_by_name() -> dict[str, Any]:
    return {r.name: r for r in ADMIN_TOOLS}


def merged() -> dict[str, Any]:
    return {m.name: m for m in ADMIN_MERGED}


def test_history_rows_present() -> None:
    assert "history_search" in rows_by_name() and "history_get" in merged()


def test_history_has_no_delete() -> None:
    # Q6: history is read and search only; deleting a stored session is for the user.
    assert "history_delete" not in rows_by_name()
    for r in ADMIN_TOOLS:
        if r.path.startswith("/admin/history"):
            assert r.method == "GET", r.name
    for path, methods in OPENAPI["paths"].items():
        if "/admin/history" in path:
            assert set(methods) == {"get"}, path


def test_history_search_schema() -> None:
    row = rows_by_name()["history_search"]
    props = row.schema["properties"]
    assert set(props) == {"q", "regex", "from", "to", "preset", "session", "limit", "before_id"}
    assert row.schema["additionalProperties"] is False
    assert props["q"]["minLength"] == 3
    assert props["regex"]["type"] == "boolean"
    assert props["limit"] == {"type": "integer", "minimum": 1, "maximum": 200, "default": 20}
    assert row.query == ("q", "regex", "from", "to", "preset", "session", "limit", "before_id")


def test_history_get_requires_id() -> None:
    tool = merged()["history_get"]
    assert tool.required == ("session_id",)
    assert props_desc(tool, "session_id") == "Session id (uuid) of the discarded session."


def props_desc(tool: Any, name: str) -> str:
    return str(tool.properties[name]["description"])


def test_leadership_withdraw_description_excludes_rollout_requests() -> None:
    desc = rows_by_name()["leadership_withdraw"].description
    assert "rollout" in desc and "409 rollout_request" in desc


async def test_history_rows_call_their_routes() -> None:
    seen: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.url.query.decode()))
        return httpx.Response(200, json=[])

    calls = [
        (
            "history_search",
            {"q": "deploy", "regex": False, "preset": "web", "limit": 20, "before_id": 9},
            (
                "GET",
                "/agent/v1/admin/history/sessions",
                "q=deploy&regex=false&preset=web&limit=20&before_id=9",
            ),
        ),
    ]
    async with harness(handler) as h:
        for name, args, want in calls:
            seen.clear()
            res = await h.call(name, args)
            assert not res.is_error, (name, res.text)
            assert seen == [want], name


async def test_history_search_exposes_the_next_cursor() -> None:
    # Ruling S-R1: the relay sends the upstream cursor in X-Next-Before-Id, also for a short or
    # empty page; the tool shows it as next_before_id so the caller can keep paging.
    pages = [
        ([{"id": 40, "slug": "a"}], {"X-Next-Before-Id": "37"}),
        ([], {"X-Next-Before-Id": "12"}),
        ([{"id": 9, "slug": "b"}], {}),
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        body, headers = pages.pop(0)
        return httpx.Response(200, json=body, headers=headers)

    async with harness(handler) as h:
        first = await h.call("history_search", {"q": "abc"})
        empty = await h.call("history_search", {"q": "abc", "before_id": 37})
        last = await h.call("history_search", {"q": "abc", "before_id": 12})
    assert first.structured == {"sessions": [{"id": 40, "slug": "a"}], "next_before_id": 37}
    assert empty.structured == {"sessions": [], "next_before_id": 12}
    assert last.structured == {"sessions": [{"id": 9, "slug": "b"}], "next_before_id": None}


def _large_hit(i: int) -> dict[str, Any]:
    """A realistic search hit: a ~420 char session summary and 3 snippets of ~250 chars."""
    return {
        "id": 1000 - i,
        "slug": f"fix-traceback-{i:04d}",
        "preset": "superleader",
        "summary": f"session {i}: " + "investigated a Traceback in the reconciler loop " * 8,
        "snippets": [f"snippet {i}.{n}: " + "Traceback (most recent call) " * 8 for n in range(3)],
    }


async def test_history_search_cursor_survives_the_output_budget() -> None:
    # any-mcp cuts a tool text at DEFAULT_BUDGET_CHARS (any_mcp.response, 40000 chars, the
    # `response_budget_chars` default of the config) and keeps the head, so the cursor must come
    # first. A 50-hit page of ~1.2k chars per hit is ~60k chars and loses its tail.
    page = [_large_hit(i) for i in range(50)]
    assert len(json.dumps(page, separators=(",", ":"))) > DEFAULT_BUDGET_CHARS

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=page, headers={"X-Next-Before-Id": "951"})

    async with harness(handler) as h:
        res = await h.call("history_search", {"q": "Traceback", "limit": 50})
    assert "[truncated:" in res.text
    assert res.text.startswith('{"next_before_id":951,"sessions":[')


async def test_history_search_default_page_fits_the_output_budget() -> None:
    seen: list[str] = []
    page = [_large_hit(i) for i in range(20)]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.query.decode())
        return httpx.Response(200, json=page, headers={"X-Next-Before-Id": "981"})

    async with harness(handler) as h:
        res = await h.call("history_search", {"q": "Traceback"})
        explicit = await h.call("history_search", {"q": "Traceback", "limit": 7})
    assert seen == ["q=Traceback&limit=20", "q=Traceback&limit=7"]
    assert "[truncated:" not in res.text
    assert res.structured is not None and res.structured["next_before_id"] == 981
    assert len(res.structured["sessions"]) == 20
    assert explicit.structured is not None


async def test_history_search_ignores_a_malformed_cursor() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[], headers={"X-Next-Before-Id": "nope"})

    async with harness(handler) as h:
        res = await h.call("history_search", {})
    assert res.structured == {"sessions": [], "next_before_id": None}


async def test_history_get_and_records_keep_their_answer_shape() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/records"):
            return httpx.Response(200, json=[{"id": 1, "kind": "event"}])
        return httpx.Response(200, json={"slug": "s"})

    sid = "6f1c1c0e-0000-4000-8000-000000000001"
    async with harness(handler) as h:
        got = await h.call("history_get", {"session_id": sid})
        recs = await h.call("history_get", {"session_id": sid, "records": True})
    assert got.structured == {"slug": "s"}
    assert recs.structured == [{"id": 1, "kind": "event"}]


def test_patch_spec_descriptions() -> None:
    plain = _PATCH_SPEC["description"]
    assert "session_messaging" not in plain
    assert "kube_access," not in plain
    assert "kube_cluster_access" in plain and "kube_namespace_access" in plain
    session = _PATCH_SPEC_SESSION["description"]
    assert "kube_cluster_access" in session and "kube_namespace_access" in session
    assert "kube_access," not in session
    assert session.count("session_messaging") == 1
    assert "a regular leader may not turn session_messaging on for its own session" in session


def test_session_discard_schema_lists_force() -> None:
    row = rows_by_name()["session_discard"]
    assert row.schema["properties"]["force"]["type"] == "boolean"
    assert row.schema["required"] == ["slug"]


async def test_session_discard_sends_force_only_when_true() -> None:
    seen: list[tuple[str, str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path, request.url.query.decode()))
        return httpx.Response(200, json={})

    path = "/agent/v1/admin/sessions/s1"
    async with harness(handler) as h:
        for args, query in (
            ({"slug": "s1"}, ""),
            ({"slug": "s1", "force": False}, ""),
            ({"slug": "s1", "force": True}, "force=true"),
        ):
            seen.clear()
            res = await h.call("session_discard", args)
            assert not res.is_error, res.text
            assert seen == [("DELETE", path, query)], args


async def test_usage_refusal_surfaces_the_code() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        body = {"error": {"code": "not_superleader", "message": "admin routes need a superleader"}}
        return httpx.Response(403, json=body)

    async with harness(handler) as h:
        res = await h.call("usage", {"what": "history"})
    assert res.is_error
    assert "not_superleader" in res.text


@pytest.mark.parametrize(
    "name,args",
    [
        (
            "proposal_put",
            {
                "op": "create",
                "kind": "preset",
                "target": "w",
                "patch": {},
                "reason": "r",
                "secrets": {},
            },
        ),
        (
            "proposal_put",
            {"op": "revise", "id": 1, "patch": {}, "secrets": {"T": {"from_env": "X"}}},
        ),
    ],
)
async def test_proposal_with_secrets_is_refused_before_any_request(
    name: str, args: dict[str, Any]
) -> None:
    seen: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    async with harness(handler) as h:
        res = await h.call(name, args)
    assert res.is_error
    assert seen == []
    assert "secret" in res.text.lower(), res.text


@pytest.mark.parametrize(
    "envs",
    [["TOK"], {}, {"tok": "BOT"}, {"TOK": "bot"}, {"TOK": 1}],
)
async def test_vault_attach_rejects_bad_envs(envs: Any) -> None:
    seen: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    async with harness(handler) as h:
        res = await h.call("vault_attach", {"ref": "web", "entry_id": "E1", "envs": envs})
        assert res.is_error
    assert seen == []


def test_vault_attach_envs_maps_entry_env_to_preset_env() -> None:
    envs = merged()["vault_attach"].properties["envs"]
    assert envs["type"] == "object" and envs["minProperties"] == 1
    assert "propertyNames" in envs and "additionalProperties" in envs


def _declared_query(method: str, path: str) -> list[str] | None:
    """Query names the vendored OpenAPI declares for a route (None: route unknown)."""
    for p, ops in OPENAPI["paths"].items():
        if norm(p) == path and method.lower() in ops:
            return ops[method.lower()].get("query", [])
    return None


@pytest.mark.parametrize("name", sorted(READ_ROWS))
def test_superleader_read_rows_are_pinned_to_the_openapi(name: str) -> None:
    method, path, query = READ_ROWS[name]
    row = rows_by_name()[name]
    assert (row.method, "/agent/v1" + norm(row.path)) == (method, path)
    assert row.query == query
    declared = _declared_query(method, path)
    assert declared is not None, "route missing from the vendored OpenAPI"
    assert set(row.query) == set(declared)
    props = row.schema["properties"]
    assert row.schema["additionalProperties"] is False
    assert set(props) == set(query) | set(re.findall(r"\{([^}]+)\}", row.path))
    if "{slug}" in row.path:
        assert row.schema["required"] == ["slug"]
    else:
        assert "required" not in row.schema


@pytest.mark.parametrize("name", sorted(READ_ROWS))
def test_superleader_read_rows_are_read_only_and_superleader_only(name: str) -> None:
    row = rows_by_name()[name]
    assert row.method == "GET" and row.body is None


async def test_read_rows_call_their_routes() -> None:
    seen: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path + "?" + request.url.query.decode()))
        return httpx.Response(200, json=[] if request.url.path.endswith("/sessions") else {})

    args = {"slug": "hive-a", "limit": 5}
    async with harness(handler) as h:
        for name in ("session_events", "session_commands"):
            assert not (await h.call(name, args)).is_error, name
        assert not (
            await h.call("sessions_admin_list", {"session_slug": "a", "label": "x"})
        ).is_error
    assert seen[0] == ("GET", "/agent/v1/admin/sessions/hive-a/events?limit=5")
    assert seen[1] == ("GET", "/agent/v1/admin/sessions/hive-a/commands?limit=5")
    assert seen[2][1] in {
        "/agent/v1/admin/sessions?label=x&session_slug=a",
        "/agent/v1/admin/sessions?session_slug=a&label=x",
    }


async def test_session_usage_tool_calls_usage_path() -> None:
    seen: list[tuple[str, str]] = []
    view = {"agents": [], "agent_summaries": [], "turns": [], "total": {"messages": 0}}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.method, request.url.path))
        return httpx.Response(200, json=view)

    async with harness(handler) as h:
        res = await h.call("session_usage", {"slug": "hive-a"})
    assert not res.is_error, res.text
    assert seen == [("GET", "/agent/v1/admin/sessions/hive-a/usage")]
    assert json.loads(res.text) == view


async def test_session_usage_tool_propagates_404() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": {"code": "not_found", "message": "no session"}})

    async with harness(handler) as h:
        res = await h.call("session_usage", {"slug": "nope"})
    assert res.is_error
    assert "not_found" in res.text


async def test_session_events_default_limit() -> None:
    queries: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        queries.append(request.url.query.decode())
        return httpx.Response(200, json=[])

    async with harness(handler) as h:
        await h.call("session_events", {"slug": "s"})
        await h.call("session_events", {"slug": "s", "limit": 7})
    assert queries == ["limit=20", "limit=7"]
    assert rows_by_name()["session_events"].schema["properties"]["limit"]["default"] == 20


def _event(i: int) -> dict[str, Any]:
    return {"id": 100 + i, "type": "tool_result", "data": {"output": "o" * 15000}}


async def test_session_events_over_budget_keeps_the_newest_and_reports_the_omitted() -> None:
    # 3 events of 15000 chars: over the 40000 budget together, two newest fit.
    page = {"events": [_event(i) for i in range(3)], "has_more_before": True, "next_after_id": None}
    assert measure(page) > DEFAULT_BUDGET_CHARS

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=page)

    async with harness(handler) as h:
        res = await h.call("session_events", {"slug": "s"})
    assert not res.is_error and "[truncated:" not in res.text
    assert len(res.text) <= DEFAULT_BUDGET_CHARS
    body = res.structured
    assert body["omitted"] == 1 and body["has_more_before"] is True
    assert [e["id"] for e in body["events"]] == [101, 102]


async def test_session_events_within_budget_is_untouched() -> None:
    page = {"events": [{"id": 1, "type": "chat", "data": {}}], "has_more_before": False}

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=page)

    async with harness(handler) as h:
        res = await h.call("session_events", {"slug": "s"})
    assert res.structured == page


def test_fit_events_ignores_a_page_of_another_shape() -> None:
    assert fit_events([1, 2], 10) == [1, 2]
    assert fit_events({"events": "x"}, 1) == {"events": "x"}


def test_superleader_read_filter_texts_match_the_upstream() -> None:
    rows = rows_by_name()
    props = rows["sessions_admin_list"].schema["properties"]
    assert "home" in props["project"]["description"]
    assert props["superleaders"]["enum"] == ["include"]
    assert merged()["usage"].properties["max_points"]["minimum"] == 10


def _session(i: int, labels: list[str] | None = None) -> dict[str, Any]:
    return {
        "id": f"id-{i}",
        "slug": f"s-{i}",
        "preset_id": "p",
        "preset_name": "Default",
        "project": "default",
        "extra_projects": ["other"],
        "status": "running",
        "desired": "running",
        "labels": labels or [],
        "hive": f"h-{i}",
        "spec": {"session_messaging": i % 2 == 0, "prompt": "x" * 5000},
        "vault": [{"entry": "e"}],
        "summary": "y" * 3000,
        "created_at": "2026-01-01T00:00:00Z",
        "leader_agent_id": "a",
    }


def test_summarize_sessions_keeps_the_planned_fields() -> None:
    rows = summarize_sessions([_session(0), _session(1), "odd"])
    assert rows[2] == "odd"
    assert rows[0] == {
        "slug": "s-0",
        "preset_name": "Default",
        "project": "default",
        "extra_projects": ["other"],
        "status": "running",
        "desired": "running",
        "labels": [],
        "hive": "h-0",
        "superleader": True,
        "created_at": "2026-01-01T00:00:00Z",
    }
    assert rows[1]["superleader"] is False
    assert summarize_sessions([{"slug": "x"}])[0]["superleader"] is False


async def test_sessions_admin_list_is_compacted() -> None:
    sessions = [_session(i) for i in range(20)]
    assert len(json.dumps(sessions, separators=(",", ":"))) > DEFAULT_BUDGET_CHARS

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=sessions)

    async with harness(handler) as h:
        res = await h.call("sessions_admin_list", {})
    assert not res.is_error and "[truncated:" not in res.text
    assert isinstance(res.structured, list) and len(res.structured) == 20
    assert "prompt" not in res.text and "summary" not in res.text


async def test_sessions_admin_list_trims_to_the_budget_and_reports_the_omitted() -> None:
    # 12 sessions with one 4000 char label each: compacted they are still over the budget.
    sessions = [_session(i, ["l" * 4000]) for i in range(12)]
    assert measure(summarize_sessions(sessions)) > DEFAULT_BUDGET_CHARS

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=sessions)

    async with harness(handler) as h:
        res = await h.call("sessions_admin_list", {})
    assert not res.is_error and "[truncated:" not in res.text
    assert len(res.text) <= DEFAULT_BUDGET_CHARS
    body = res.structured
    kept = body["sessions"]
    assert 0 < len(kept) < 12
    assert body["omitted"] == 12 - len(kept)
    assert [r["slug"] for r in kept] == [f"s-{i}" for i in range(len(kept))]


def test_fit_sessions_leaves_a_fitting_list_alone() -> None:
    rows = summarize_sessions([_session(0)])
    assert fit_sessions(rows, DEFAULT_BUDGET_CHARS) is rows


def test_fit_sessions_drops_the_tail_of_a_list_over_the_budget() -> None:
    rows = summarize_sessions([_session(i) for i in range(3)])
    one = measure(rows[:1]) + 40
    out = fit_sessions(rows, one)
    assert out == {"omitted": 2, "sessions": rows[:1]}
    assert measure(out) <= one


SLICE3 = ["session_message_cancel", "spec_delete"]
SLICE3_ROUTES = {
    "session_message_cancel": ("DELETE", "/agent/v1/admin/sessions/{}/messages/{}"),
    "spec_delete": ("DELETE", "/agent/v1/admin/specs/{}"),
}


@pytest.mark.parametrize("name", SLICE3)
def test_slice3_write_rows_are_pinned_to_the_openapi(name: str) -> None:
    known = {(m.upper(), norm(p)) for p, ms in OPENAPI["paths"].items() for m in ms}
    row = rows_by_name()[name]
    route = (row.method, "/agent/v1" + norm(row.path))
    assert route == SLICE3_ROUTES[name]
    assert route in known


def test_preset_patch_takes_manageable_false_only() -> None:
    prop = rows_by_name()["preset_patch"].schema["properties"]["superleader_manageable"]
    assert prop["type"] == "boolean" and prop["enum"] == [False]
    assert "open_proposals" in prop["description"]


async def test_preset_patch_refuses_manageable_true_by_schema() -> None:
    seen: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.content)
        return httpx.Response(200, json={})

    async with harness(handler) as h:
        bad = await h.call("preset_patch", {"ref": "web", "superleader_manageable": True})
        good = await h.call("preset_patch", {"ref": "web", "superleader_manageable": False})
    assert bad.is_error and len(seen) == 1
    assert not good.is_error
    assert json.loads(seen[0]) == {"superleader_manageable": False}


_CHAIN_IDS = ["11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"]


@pytest.mark.parametrize("name", ["schedule", "webhook"])
def test_chain_tools_take_then_schedule_ids(name: str) -> None:
    tool = merged()[name]
    prop = tool.properties["then_schedule_ids"]
    assert prop["type"] == ("array" if name == "schedule" else ["array", "null"])
    assert prop["items"] == {"type": "string"}
    assert prop["maxItems"] == 10
    for op in ("create", "update"):
        assert "then_schedule_ids" in tool.ops[op].optional, op


async def test_chain_ids_are_forwarded_in_the_body() -> None:
    seen: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, body))
        return httpx.Response(200, json={"ok": True})

    sched = {"name": "n", "cron": "* * * * *", "preset_id": "p", "prompt": "x"}
    async with harness(handler) as h:
        for name, args in (
            ("schedule", {"action": "create", **sched}),
            (
                "schedule",
                {"action": "update", "schedule_id": "7", **sched, "session_overrides": None},
            ),
            ("webhook", {"action": "create", "type": "github", "preset_id": "p"}),
            ("webhook", {"action": "update", "id": "e1"}),
        ):
            seen.clear()
            res = await h.call(name, {**args, "then_schedule_ids": _CHAIN_IDS})
            assert not res.is_error, (name, res.text)
            assert seen[-1][2]["then_schedule_ids"] == _CHAIN_IDS, name
            assert len(seen) == 1, name


async def test_chain_ids_over_ten_are_rejected() -> None:
    async with harness(ok) as h:
        res = await h.call(
            "webhook",
            {"action": "update", "id": "e1", "then_schedule_ids": [str(i) for i in range(11)]},
        )
        assert res.is_error


async def test_schedule_update_without_chain_ids_keeps_the_current_links() -> None:
    seen: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, body))
        if request.method == "GET":
            return httpx.Response(200, json={"id": "7", "then_schedule_ids": _CHAIN_IDS})
        return httpx.Response(200, json={"ok": True})

    async with harness(handler) as h:
        res = await h.call(
            "schedule",
            {
                "action": "update",
                "schedule_id": "7",
                "name": "n",
                "cron": "* * * * *",
                "preset_id": "p",
                "prompt": "x",
            },
        )
        assert not res.is_error, res.text
        assert [s[:2] for s in seen] == [
            ("GET", "/agent/v1/admin/schedules/schedules/7"),
            ("PUT", "/agent/v1/admin/schedules/schedules/7"),
        ]
        assert seen[1][2]["then_schedule_ids"] == _CHAIN_IDS
        seen.clear()
        res = await h.call(
            "schedule",
            {
                "action": "update",
                "schedule_id": "7",
                "name": "n",
                "cron": "* * * * *",
                "preset_id": "p",
                "prompt": "x",
                "then_schedule_ids": [],
                "session_overrides": None,
            },
        )
        assert [s[0] for s in seen] == ["PUT"]
        assert seen[0][2]["then_schedule_ids"] == []


_OVERRIDES = {"replicas": 2, "start_prompt": "dream", "usage_quota": {"five_hour_pct": 50}}
_SCHED_ARGS = {
    "schedule_id": "7",
    "name": "n",
    "cron": "* * * * *",
    "preset_id": "p",
    "prompt": "x",
}


@pytest.mark.parametrize("action", ["create", "update"])
async def test_schedule_sends_session_overrides(action: str) -> None:
    seen: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, body))
        return httpx.Response(200, json={"id": "7"})

    async with harness(handler) as h:
        args = {**_SCHED_ARGS, "session_overrides": _OVERRIDES, "then_schedule_ids": []}
        if action == "create":
            args.pop("schedule_id")
        res = await h.call("schedule", {"action": action, **args})
        assert not res.is_error, res.text
        assert seen[-1][2]["session_overrides"] == _OVERRIDES
        args["session_overrides"] = {"replicas": 0}
        bad = await h.call("schedule", {"action": action, **args})
        assert bad.is_error


async def test_schedule_update_without_session_overrides_keeps_the_stored_ones() -> None:
    seen: list[tuple[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, body))
        if request.method == "GET":
            return httpx.Response(
                200,
                json={"id": "7", "then_schedule_ids": [], "session_overrides": _OVERRIDES},
            )
        return httpx.Response(200, json={"ok": True})

    async with harness(handler) as h:
        res = await h.call("schedule", {"action": "update", **_SCHED_ARGS})
        assert not res.is_error, res.text
        assert seen[1][1]["session_overrides"] == _OVERRIDES
        seen.clear()
        await h.call(
            "schedule",
            {"action": "update", **_SCHED_ARGS, "then_schedule_ids": [], "session_overrides": None},
        )
        assert [s[0] for s in seen] == ["PUT"]
        assert seen[0][1]["session_overrides"] is None


async def test_chat_history_of_a_room_default_limit_and_fit() -> None:
    queries: list[tuple[str, str]] = []
    messages = [{"id": f"m{i}", "text": "x" * 3000} for i in range(100)]
    page = {"room_id": "!a:x", "messages": messages, "has_more_before": True}

    def handler(request: httpx.Request) -> httpx.Response:
        queries.append((request.url.path, request.url.query.decode()))
        return httpx.Response(200, json=page)

    async with harness(handler) as h:
        res = await h.call("chat_history", {"room_id": "!a:x", "from": "Ann"})
    assert not res.is_error and "[truncated:" not in res.text
    assert queries == [("/agent/v1/admin/chats/rooms/!a:x/messages", "from=Ann&limit=20")]
    body = res.structured
    assert body["omitted"] > 0 and body["messages"][-1]["id"] == "m99"


def test_fit_events_key_parameter() -> None:
    page = {"messages": [{"id": i, "t": "x" * 100} for i in range(10)]}
    shaped = fit_events(page, 400, key="messages")
    assert shaped["omitted"] > 0 and shaped["messages"][-1]["id"] == 9
    assert fit_events(page, 10**6, key="messages") is page


def test_fit_events_dropping_older_items_sets_has_more_before() -> None:
    for key in ("messages", "events"):
        page = {key: [{"id": i, "t": "x" * 100} for i in range(10)], "has_more_before": False}
        shaped = fit_events(page, 400, key=key)
        assert shaped["omitted"] > 0 and shaped["has_more_before"] is True
        assert page["has_more_before"] is False
        whole = fit_events(page, 10**6, key=key)
        assert whole is page and whole["has_more_before"] is False


BACKUP_ROUTES = [("backups_copy", "POST", "/agent/v1/admin/backups/copy")]


@pytest.mark.parametrize(("name", "method", "path"), BACKUP_ROUTES)
def test_backup_tools_bind_routes(name: str, method: str, path: str) -> None:
    row = rows_by_name()[name]
    assert (row.method, "/agent/v1" + norm(row.path)) == (method, path)
    assert method.lower() in OPENAPI["paths"].get(
        next((p for p in OPENAPI["paths"] if norm(p) == path), ""), {}
    )
    assert row.schema["additionalProperties"] is False


def test_archives_tools_gone() -> None:
    assert not [r.name for r in ADMIN_TOOLS if r.name.startswith("archives_")]
    assert not [r.path for r in ADMIN_TOOLS if "/archives" in r.path]


def test_backups_copy_has_no_merge_arg() -> None:
    props = rows_by_name()["backups_copy"].schema["properties"]
    assert set(props) == {"source", "source_version", "target"}
    assert rows_by_name()["backups_copy"].schema["required"] == ["source", "target"]


async def test_backup_tools_call_their_routes() -> None:
    seen: list[tuple[str, str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, request.url.query.decode(), body))
        return httpx.Response(200, json={"ok": True})

    calls = [
        ("backups_copy", {"source": "a", "source_version": "v1", "target": "b"}),
    ]
    async with harness(handler) as h:
        for name, args in calls:
            assert not (await h.call(name, args)).is_error, name
    assert seen == [
        (
            "POST",
            "/agent/v1/admin/backups/copy",
            "",
            {"source": "a", "source_version": "v1", "target": "b"},
        ),
    ]


def test_entry_backup_tools_are_gone() -> None:
    assert {"backup_save", "backup_status"}.isdisjoint(rows_by_name())


VOLUME_CALLS = [
    ("volume_save", {"name": "data"}, "POST", "/agent/v1/volumes/data/save", "", None),
    (
        "volume_attach",
        {
            "ref": "dev",
            "volume_id": "v-1",
            "mode": "rw",
            "mount_path": "/data",
            "backup_restore": True,
        },
        "POST",
        "/agent/v1/admin/presets/dev/volumes/v-1",
        "",
        {"mode": "rw", "mount_path": "/data", "backup_restore": True},
    ),
    (
        "volume_create",
        {
            "name": "data",
            "projects": ["p1"],
            "reason": "shared cache",
            "size": "10Gi",
            "exclude": ["tmp"],
        },
        "POST",
        "/agent/v1/admin/volumes",
        "",
        {
            "name": "data",
            "projects": ["p1"],
            "reason": "shared cache",
            "size": "10Gi",
            "exclude": ["tmp"],
        },
    ),
]


@pytest.mark.parametrize(("name", "args", "method", "path", "query", "body"), VOLUME_CALLS)
async def test_volume_tools_map_to_their_routes(
    name: str, args: dict[str, Any], method: str, path: str, query: str, body: Any
) -> None:
    seen: list[tuple[str, str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent = json.loads(request.content) if request.content else None
        seen.append((request.method, request.url.path, request.url.query.decode(), sent))
        return httpx.Response(200, json={"ok": True})

    async with harness(handler) as h:
        assert not (await h.call(name, args)).is_error
    assert seen == [(method, path, query, body)]


_SHARED = {
    "model": "sonnet",
    "effort": "high",
    "replicas": 2,
    "max_replicas": 3,
    "start_prompt": "",
    "start_prompt_append": "extra",
    "usage_quota": {"five_hour_pct": 50, "seven_day_soft_pct": 70},
    "resources": {"requests": {"cpu": "1"}, "limits": {"memory": "2Gi"}},
    "mcp_servers": {
        "git": {"type": "stdio", "command": "git-mcp", "args": ["--ro"], "env": {"T": "${TOKEN}"}},
        "docs": {"type": "sse", "url": "https://docs.example/mcp", "headers": {"A": "${B}"}},
    },
}
_OVERRIDE_CALLS = [
    ("session_create", {"preset_id": "web"}, "overrides"),
    (
        "schedule",
        {
            **{k: v for k, v in _SCHED_ARGS.items() if k != "schedule_id"},
            "action": "create",
            "then_schedule_ids": [],
        },
        "session_overrides",
    ),
    ("webhook", {"action": "create", "type": "github", "preset_id": "p"}, "overrides"),
    ("webhook", {"action": "update", "id": "3"}, "overrides"),
    ("chat_connector", {"action": "settings", "room_id": "r1"}, "overrides"),
]


_MCP_TOOLS = {"session_create", "schedule"}


def _without_mcp(ov: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in ov.items() if k != "mcp_servers"}


@pytest.mark.parametrize(("tool", "args", "key"), _OVERRIDE_CALLS)
async def test_overrides_are_forwarded_and_the_core_is_refused(
    tool: str, args: dict[str, Any], key: str
) -> None:
    seen: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    async with harness(handler) as h:
        sent = _SHARED if tool in _MCP_TOOLS else _without_mcp(_SHARED)
        res = await h.call(tool, {**args, key: sent})
        assert not res.is_error, res.text
        assert seen[-1][key] == sent
        for bad in (
            {"image": "x"},
            {"wrapper": {}},
            {"usage_quota": {"image": 1}},
            {"resources": {"limits": {"gpu": "1"}}},
            {"usage_quota": {"five_hour_pct": 0}},
            {"model": ""},
            {"mcp_servers": {"any-mcp": {"type": "http", "url": "https://x"}}},
            {"mcp_servers": {"ccw": {"type": "http", "url": "https://x"}}},
            {"mcp_servers": {"bad name": {"type": "http", "url": "https://x"}}},
            {"mcp_servers": {f"s{i}": {"type": "http", "url": "https://x"} for i in range(9)}},
            {"mcp_servers": {"a": {"type": "stdio", "url": "https://x"}}},
            {"mcp_servers": {"a": {"type": "http", "url": "https://x", "command": "c"}}},
        ):
            refused = await h.call(tool, {**args, key: bad})
            assert refused.is_error, bad
        assert len(seen) == 1


@pytest.mark.parametrize(("tool", "args", "key"), _OVERRIDE_CALLS)
def test_mcp_servers_is_offered_only_on_session_and_schedule_overrides(
    tool: str, args: dict[str, Any], key: str
) -> None:
    del args
    row = rows_by_name().get(tool) or merged()[tool]
    properties = row.schema["properties"] if tool in rows_by_name() else row.properties
    ov = properties[key]
    assert ("mcp_servers" in ov["properties"]) == (tool in _MCP_TOOLS)
    assert ("mcp_servers" in ov["description"]) == (tool in _MCP_TOOLS)


_OMITTED = object()


@pytest.mark.parametrize("sent", [_OMITTED, None, {}])
@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("session_create", {"preset_id": "web"}),
        ("webhook", {"action": "update", "id": "3"}),
        ("chat_connector", {"action": "settings", "room_id": "r1"}),
    ],
)
async def test_overrides_clear_semantics_reach_upstream_as_sent(
    tool: str, args: dict[str, Any], sent: Any
) -> None:
    seen: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"ok": True})

    call = args if sent is _OMITTED else {**args, "overrides": sent}
    async with harness(handler) as h:
        assert not (await h.call(tool, call)).is_error
    body = seen[0]
    if sent is _OMITTED:
        assert "overrides" not in body
    else:
        assert body["overrides"] == sent
