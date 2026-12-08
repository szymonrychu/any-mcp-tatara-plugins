"""The orchestrator plugin: agents call the agents-orchestrator agent API ``/agent/v1``.

Besides leadership, locks, scale, init scripts, session messaging and the activity pull, it
offers the chat tools ``chat_rooms``, ``chat_history`` and ``chat_attachment`` (a leader reaches
a chat room with a ``<chat-send ...>`` envelope at a line start of its answer, not with a tool)
and the room memory tool ``chat_notes``. A chat room and a session are bound one to one: a
session talks in at most one room, its bound room. ``self_close`` lets the leader of a finished
session ask the orchestrator to discard it once every agent is idle. Tools that reach several
routes (``me``, ``lock``, ``scale``, ``chat_*``, ``project``, ``todo``, ``spec_get``, ...) are
merged tools (``merged.py``): an argument picks the route. The volume tools and the superleader
admin tools are declared in ``admin.py``.
"""

from __future__ import annotations

import dataclasses
import os
import time
from collections.abc import Mapping, Sequence
from typing import Any

import httpx
from pydantic import BaseModel, ConfigDict, model_validator

from any_mcp.errors import ToolInputError, UpstreamError, error_result, redact
from any_mcp.http import execute_binding
from any_mcp.plugin import Plugin
from any_mcp.types import HttpBinding, RawResponse, ToolCall, ToolResult, ToolSpec

from .admin import (
    ADMIN_MERGED,
    ADMIN_TOOLS,
    CHAT_FROM,
    CHAT_HISTORY_LIMIT,
    CHAT_LIMIT,
    CHAT_MSO_ID,
    HISTORY_SEARCH_LIMIT,
    SESSION_EVENTS_LIMIT,
    fit_events,
    fit_sessions,
    summarize_sessions,
)
from .common import HANDLED
from .descriptions import DESCRIPTIONS, HIVE_TOOLS, hive_description
from .fit import fit_task, summarize_tasks
from .memory import MEMORY_MERGED
from .merged import Merged, Route
from .mindmap import MINDMAP_MERGED, NOTES_MAX, mindmap_tools
from .mindmap import route as mindmap_route
from .plan import PLAN_MERGED, plan_tools
from .plan_local import local_plan_specs, plan_export, plan_questions_ask, plan_steps_push
from .project_chat import PROJECT_CHAT_READ_LIMIT, project_chat_tools
from .projects import PROJECT_MERGED
from .secrets_local import (
    CREDENTIAL_TOOLS,
    SecretResolveError,
    secret_error_result,
    secrets_root,
    validate_to_file,
    write_credential,
)
from .slim import LIST_LIMIT, READ_DEFAULTS, fit_records, shaper
from .specs import SPEC_MERGED, spec_tools
from .specs_local import (
    SpecLocalError,
    artifact_html,
    confine,
    local_spec_specs,
    spec_pull,
    spec_push,
    workdir,
)
from .tasks import SUMMARY_EVENTS, TASK_LIST_LIMIT, TASK_MERGED, TASK_WINDOW_DEFAULT, task_tools
from .views import ACKS, task_view

__all__ = ["OrchestratorPlugin"]

_BASE = "/agent/v1"
# The relay sends the upstream's next page cursor in this header (also on an empty page).
_NEXT_CURSOR_HEADER = "x-next-before-id"
_ERROR_LIMIT = 1000
_TAIL_ITEMS = 10
_MISSING_INLINE_ITEMS = 30
_TAIL_LIMIT = 600
# Answers the plugin shrinks itself are read whole, bounded: the default read cap is the output
# budget in bytes and would cut a larger body into invalid JSON.
_LARGE_READ_CAP = 16 * 1024 * 1024
# How long a read of the caller's role (``GET /agent/v1/me``) is trusted; the plugin's periodic
# reload runs at the same interval, so a role change shows within about two of them.
ROLE_TTL = 30.0


class OrchestratorConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str
    token: str
    session: str
    agent: str
    slug: str
    max_replicas: int = 1
    static: bool = False
    hive: bool = False
    auto_compact_pct: int | None = None
    secrets_dir: str | None = None
    workdir: str | None = None
    # Plugin-local tool names listed to a member and to the leader of the session; without
    # either key every tool is listed. The orchestrator's gates stay authoritative.
    member_tools: list[str] | None = None
    leader_tools: list[str] | None = None

    @model_validator(mode="after")
    def _default_workdir(self) -> OrchestratorConfig:
        if self.workdir is None:
            self.workdir = os.getcwd()
        return self


_HANDOFF_LIST: dict[str, Any] = {
    "type": "array",
    "maxItems": 50,
    "items": {"type": "string", "maxLength": 2000},
}


def _schema(properties: dict[str, Any], required: Sequence[str] = ()) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = list(required)
    return schema


_PATHS = {"type": "array", "items": {"type": "string"}, "description": "File paths in the workdir."}
# Calls that read or move leadership: the plugin re-checks the role after them.
# Webhook actions whose answer may carry an issued credential (the only ones read whole).
_ISSUING_ACTIONS = frozenset({"create", "update", "clone", "rotate"})
_NOTES_TOOLS = frozenset({"mindmap_node", "mindmap_note_put"})
_ROLE_CALLS = frozenset({"me", "leadership_withdraw", "handoff_submit"})

_ABANDON = {
    "type": "array",
    "maxItems": 50,
    "items": {
        "type": "object",
        "properties": {
            "item": {"type": "string", "minLength": 1, "maxLength": 2000},
            "why": {"type": "string", "minLength": 10, "maxLength": 2000},
        },
        "required": ["item", "why"],
        "additionalProperties": False,
    },
}
_HANDOFF = ("doing", "done", "in_flight", "next", "open_requests", "results", "gotchas", "abandon")
_SLUG = {"type": "string", "description": "Slug of another session (superleader only)."}
_HOOK_KINDS = (
    "at",
    "every",
    "usage",
    "session_stopped",
    "spec_created",
    "spec_updated",
    "decision_answered",
    "task_updated",
)
_CHAT_PAGE = ("before", "after", "from", "limit")
# Merged tools of this module; their descriptions are in OrchestratorPlugin._descriptions.
_CORE_MERGED = (
    Merged(
        "me",
        DESCRIPTIONS["me"],
        {
            "meta": {"type": "boolean", "description": "Deploy metadata (superleader only)."},
        },
        {
            "": Route("GET", "/me"),
            "meta": Route("GET", "/admin/meta"),
        },
        scopes=("meta",),
    ),
    Merged(
        "handoff_submit",
        DESCRIPTIONS["handoff_submit"],
        {
            "doing": {"type": "string", "maxLength": 4000},
            **{k: _HANDOFF_LIST for k in _HANDOFF[1:-1]},
            "abandon": _ABANDON,
            "handover": {"type": "boolean", "description": "Hand hive leadership over instead."},
            "reason": {"type": "string", "minLength": 1, "maxLength": 2000},
            "handled": HANDLED,
            "to": {"type": ["string", "null"], "description": "Agent name."},
            "epoch": {"type": "integer"},
        },
        {
            "": Route("POST", "/handoff", (), (*_HANDOFF, "handled", "to", "epoch"), body=True),
            "handover": Route(
                "POST", "/leadership/handover", (), ("reason", "epoch", "to", "handled"), body=True
            ),
        },
        scopes=("handover",),
    ),
    Merged(
        "lock",
        DESCRIPTIONS["lock"],
        {
            "action": {"type": "string", "enum": ["claim", "release", "list", "reassign"]},
            "slug": _SLUG,
            "paths": _PATHS,
            "path": {"type": "string"},
            "to": {"type": ["string", "null"], "description": "Agent name; null releases."},
        },
        {
            "claim": Route("POST", "/locks/claim", ("paths",), body=True),
            "release": Route("POST", "/locks/release", ("paths",), body=True),
            "list": Route("GET", "/locks"),
            "list+slug": Route("GET", "/admin/sessions/{slug}/locks", ("slug",)),
            "reassign": Route("POST", "/locks/reassign", ("path",), ("to",), body=True),
            "reassign+slug": Route(
                "POST",
                "/admin/sessions/{slug}/locks/reassign",
                ("slug", "path"),
                ("to",),
                body=True,
            ),
        },
        selectors=("action",),
        scopes=("slug",),
        required=("action",),
    ),
    Merged(
        "hook",
        DESCRIPTIONS["hook"],
        {
            "action": {"type": "string", "enum": ["create", "list", "delete"]},
            "id": {"type": "string", "description": "delete: hook id, H-<n> or <n>."},
            "kind": {
                "type": "string",
                "enum": list(_HOOK_KINDS),
                "description": "create: the event. at and every are time, usage a plan "
                "window, the rest fire from another session or the taskboard. task_updated "
                "filters on task or project and fires on status, assignee and comment changes.",
            },
            "prompt": {
                "type": "string",
                "minLength": 1,
                "maxLength": 2000,
                "description": "create: queued when it fires.",
            },
            "at": {
                "type": "string",
                "description": "at: future ISO time, within a year; fires once.",
            },
            "interval_seconds": {
                "type": "integer",
                "minimum": 60,
                "description": "every: period in seconds.",
            },
            "start_at": {
                "type": "string",
                "description": "every: first fire as ISO timestamp, default one interval from now.",
            },
            "count": {
                "type": "integer",
                "minimum": 1,
                "description": "every: fires before the hook is deleted, default endless.",
            },
            "metric": {
                "type": "string",
                "enum": ["seven_day", "five_hour"],
                "description": "usage: the plan window.",
            },
            "threshold_pct": {
                "type": "integer",
                "minimum": 1,
                "maximum": 100,
                "description": "usage: fires once per crossing, re-armed when below.",
            },
            "session": {
                "type": "string",
                "description": "session_stopped: slug of the session; fires once when it stops.",
            },
            "project": {
                "type": "string",
                "description": (
                    "Project for spec_created, spec_updated, decision_answered and "
                    "task_updated, used "
                    "instead of a spec or task key. Defaults to your home project when no "
                    "key is given; a project outside your scope gets 403 project_scope."
                ),
            },
            "spec": {
                "type": "string",
                "description": (
                    "spec_updated: spec key (fires for its edits) instead of project. A "
                    "decision_answered event carrying a spec also fires spec_updated hooks "
                    "for that spec or its project."
                ),
            },
            "by_user": {
                "type": "boolean",
                "description": "spec_updated: only the user's edits (default true).",
            },
            "task": {
                "type": "string",
                "description": "decision_answered, task_updated: task key instead of project.",
            },
            "once": {
                "type": "boolean",
                "description": "create: delete the hook after its first fire.",
            },
            "fresh_start": {
                "type": "boolean",
                "description": (
                    "create: the hook survives its owner; when it fires it starts a new "
                    "session from the owner's preset with the prompt."
                ),
            },
            "deliver_to": {
                "type": "string",
                "description": (
                    "create, superleader only (403 deliver_to_forbidden otherwise): slug of "
                    "another active session in your scope (not yourself; 404 not_found) that "
                    "receives the prompt as `Hook H-<n> fired (...) from <your slug>: <prompt>`. "
                    "The hook dies with you or the recipient."
                ),
            },
        },
        {
            "create": Route(
                "POST",
                "/hooks",
                ("kind", "prompt"),
                (
                    "at",
                    "interval_seconds",
                    "start_at",
                    "count",
                    "metric",
                    "threshold_pct",
                    "session",
                    "project",
                    "spec",
                    "by_user",
                    "task",
                    "once",
                    "deliver_to",
                    "fresh_start",
                ),
                body=True,
            ),
            "list": Route("GET", "/hooks"),
            "delete": Route("DELETE", "/hooks/{id}", ("id",)),
        },
        selectors=("action",),
        required=("action",),
    ),
    Merged(
        "artifact",
        DESCRIPTIONS["artifact"],
        {
            "action": {"type": "string", "enum": ["put", "get", "list"]},
            "name": {
                "type": "string",
                "pattern": "^[a-z0-9][a-z0-9-]{0,62}$",
                "description": "put, get: artifact name.",
            },
            "path": {
                "type": "string",
                "description": "put: one .html file inside the workdir, one self-contained page: "
                "inline CSS and JS; scripts only from cdnjs.cloudflare.com, cdn.jsdelivr.net, "
                "unpkg.com, cdn.tailwindcss.com, code.jquery.com; fonts from Google Fonts; no "
                "fetch or XHR (connect-src none), inline the data; wrap localStorage in "
                "try/catch; add @media print rules.",
            },
            "version": {
                "type": "integer",
                "minimum": 1,
                "description": "get: version; default the newest.",
            },
        },
        {
            "put": Route("PUT", "/artifacts/{name}", ("name", "html"), body=True),
            "get": Route("GET", "/artifacts/{name}", ("name",), ("version",), query=("version",)),
            "list": Route("GET", "/artifacts"),
        },
        selectors=("action",),
        required=("action",),
    ),
    Merged(
        "scale",
        DESCRIPTIONS["scale"],
        {"replicas": {"type": "integer"}, "slug": _SLUG},
        {
            "": Route("POST", "/scale", ("replicas",), body=True),
            "slug": Route("POST", "/admin/sessions/{slug}/scale", ("slug", "replicas"), body=True),
        },
        scopes=("slug",),
        required=("replicas",),
    ),
    Merged(
        "init_scripts",
        DESCRIPTIONS["init_scripts"],
        {
            "action": {"type": "string", "enum": ["get", "edit"]},
            "scripts": {"type": "array", "items": {"type": "string"}},
        },
        {
            "get": Route("GET", "/init-scripts"),
            "edit": Route("PUT", "/init-scripts", ("scripts",), body=True),
        },
        selectors=("action",),
        defaults={"action": "get"},
    ),
    Merged(
        "chat_rooms",
        DESCRIPTIONS["chat_rooms"],
        {
            "scope": {"type": "string", "enum": ["own", "projects"]},
            "kind": {"type": "string"},
            "access": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 200},
        },
        {
            "own": Route("GET", "/chat/rooms"),
            # limit is not sent: the shaper pages the room list
            "projects": Route(
                "GET",
                "/admin/chats/rooms",
                (),
                ("kind", "access", "limit"),
                query=("kind", "access"),
                fill={"limit": LIST_LIMIT},
            ),
        },
        selectors=("scope",),
        defaults={"scope": "own"},
    ),
    Merged(
        "chat_history",
        DESCRIPTIONS["chat_history"],
        {
            "room_id": {"type": "string", "description": "Chat room id; omitted: your room."},
            "before": CHAT_MSO_ID,
            "after": CHAT_MSO_ID,
            "from": CHAT_FROM,
            "limit": CHAT_LIMIT,
        },
        {
            "": Route("GET", "/chat/history", (), _CHAT_PAGE, query=_CHAT_PAGE),
            "room_id": Route(
                "GET",
                "/admin/chats/rooms/{room_id}/messages",
                ("room_id",),
                _CHAT_PAGE,
                query=_CHAT_PAGE,
            ),
        },
        scopes=("room_id",),
    ),
    Merged(
        "chat_attachment",
        DESCRIPTIONS["chat_attachment"],
        {
            "op": {"type": "string", "enum": ["fetch", "status"]},
            "id": {
                "type": "string",
                "pattern": "^m[1-9][0-9]*$",
                "description": "op fetch: the m<n> of a message with an attachment.",
            },
            "request_id": {
                "type": "string",
                "pattern": "^a[1-9][0-9]*$",
                "description": "op status: the a<n> op fetch answered.",
            },
        },
        {
            "fetch": Route("POST", "/chat/attachments", ("id",), body=True),
            "status": Route("GET", "/chat/attachments/{request_id}", ("request_id",)),
        },
        selectors=("op",),
        required=("op",),
    ),
)
_MERGED: dict[str, Merged] = {
    m.name: m
    for m in (
        *_CORE_MERGED,
        *TASK_MERGED,
        *PROJECT_MERGED,
        *MEMORY_MERGED,
        *SPEC_MERGED,
        *PLAN_MERGED,
        *ADMIN_MERGED,
        *MINDMAP_MERGED,
    )
}


def _leads(me: Any) -> bool | None:
    """Whether a ``GET /me`` answer names the caller as leader (``leader`` is the leader's pod
    name); None for an answer that is not one and while the leader slot is vacant."""
    if not isinstance(me, dict) or not isinstance(me.get("pod_name"), str):
        return None
    if me.get("leader") is None:
        return None
    return me["leader"] == me["pod_name"]


_INLINE_MISSING = frozenset({"spec_documents_missing"})


class OrchestratorPlugin(Plugin):
    """Offer the orchestrator's agent API (leadership, file locks, scale, init scripts, session
    messaging, chat) as tools."""

    name = "orchestrator"
    Config = OrchestratorConfig
    reload_every = ROLE_TTL
    _abstract = False
    # The caller's role: True leader, False member, None not read yet (or the read failed).
    _leader: bool | None = None
    _role_read_at: float | None = None

    @property
    def cfg(self) -> OrchestratorConfig:
        config = self.ctx.config
        assert isinstance(config, OrchestratorConfig)
        return config

    async def credentials(self, call: ToolCall) -> Mapping[str, str]:
        return self._auth()

    def _auth(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.cfg.token}", "X-Orch-Session": self.cfg.session}

    def _role_lists(self) -> bool:
        return self.cfg.member_tools is not None or self.cfg.leader_tools is not None

    async def _read_role(self) -> bool | None:
        """Whether this pod leads its session, from ``GET /me``; None when unreadable. A
        session that is not a hive has one agent, which leads it."""
        if not self.cfg.hive:
            return True
        url = self.cfg.base_url.rstrip("/") + f"{_BASE}/me"
        try:
            response = await self.ctx.http.get(url, headers=self._auth())
            body = response.json() if response.is_success else None
        except (httpx.HTTPError, ValueError):
            return None
        return _leads(body)

    def _set_role(self, leader: bool | None) -> bool:
        """Cache a role read; True when it differs from the role the tool list was built for.
        None (unreadable, or a vacant leader slot) forgets the role, so both lists are offered
        instead of a stale one, and the read is retried on the next reload."""
        changed = leader != self._leader
        self._leader = leader
        if leader is not None:
            self._role_read_at = time.monotonic()
        return changed

    def _listed(self, specs: Sequence[ToolSpec]) -> list[ToolSpec]:
        """The tools of the current role: the leader or member list; with the role unknown,
        both lists; a role without a list gets every tool."""
        cfg = self.cfg
        if self._leader is None:
            lists = (cfg.member_tools, cfg.leader_tools)
        else:
            lists = (cfg.leader_tools if self._leader else cfg.member_tools,)
        if any(names is None for names in lists):
            return list(specs)
        wanted = {name for names in lists if names is not None for name in names}
        return [s for s in specs if s.name in wanted]

    async def _after_role_call(self, call: ToolCall, raw: RawResponse) -> RawResponse:
        """``me`` answers the role, and a new leader reads it first after taking over: re-list
        the tools when it changed. A handover or withdrawal also moves leadership: mark the
        cached role stale so the next reload reads it again."""
        if not self._role_lists() or not self.cfg.hive:
            return raw
        if call.spec.name == "me":
            try:
                leader = _leads(raw.json())
            except ValueError:
                leader = None
            if self._set_role(leader):
                self.ctx.request_reload()
            return raw
        self._role_read_at = None
        self.ctx.request_reload()
        return raw

    async def call(self, call: ToolCall) -> RawResponse:
        """Run the call, then shape the answer of a tool that has a shaper (``slim.SHAPERS``)."""
        merged = _MERGED.get(call.spec.name)
        key = merged.key_of(call.arguments) if merged is not None else ""
        shape = shaper(call.spec.name, key)
        sent = dict(call.arguments)
        records = call.spec.name == "history_get" and key == "records"
        raw = await self._call(call, shape is not None or records)
        if records:
            return self._fit_records(raw)
        if shape is None:
            return raw
        try:
            body = raw.json()
        except ValueError:
            return raw
        return RawResponse.from_value(shape(body, sent))

    def _fit_records(self, raw: RawResponse) -> RawResponse:
        try:
            page = raw.json()
        except ValueError:
            return raw
        fitted = fit_records(page, self.ctx.response_budget_chars)
        return raw if fitted is page else RawResponse.from_value(fitted)

    def _notes_from_file(self, call: ToolCall) -> ToolCall:
        """Replace ``file_path`` of a mindmap notes tool by the file's text as ``notes``."""
        args = dict(call.arguments)
        takes_notes = call.spec.name in _NOTES_TOOLS and (
            call.spec.name != "mindmap_node" or args.get("op") in ("create", "update")
        )
        if not takes_notes:
            return call
        if (path := args.pop("file_path", None)) is None:
            return call.with_arguments(args)
        if "notes" in args:
            raise ToolInputError([("file_path", "send file_path or notes, not both")])
        try:
            with open(confine(path, workdir(self.cfg)), encoding="utf-8") as fh:
                notes = fh.read(NOTES_MAX + 1)
        except (OSError, UnicodeDecodeError) as exc:
            reason = f"cannot read file: {type(exc).__name__}"
            raise ToolInputError([("file_path", reason)]) from exc
        if len(notes) > NOTES_MAX:
            raise ToolInputError([("file_path", f"file longer than {NOTES_MAX} characters")])
        return call.with_arguments({**args, "notes": notes})

    async def _call(self, call: ToolCall, whole: bool) -> RawResponse:  # noqa: C901, PLR0911, PLR0912, PLR0915
        merged = _MERGED.get(call.spec.name)
        key = merged.key_of(call.arguments) if merged is not None else ""
        # A schedule update replaces every field: resend stored chain links and session
        # overrides when omitted.
        keep_chain = (
            call.spec.name == "schedule"
            and call.arguments.get("action") == "update"
            and not {"then_schedule_ids", "session_overrides"} <= call.arguments.keys()
        )
        call = self._notes_from_file(call)
        if call.spec.name == "artifact" and call.arguments.get("action") == "put":
            html = artifact_html(self.cfg, call.arguments.get("path"))
            args = {k: v for k, v in call.arguments.items() if k != "path"}
            call = call.with_arguments({**args, "html": html})
        if merged is not None:
            call = merged.resolve(call, self.cfg.base_url)
        if call.spec.name in _ROLE_CALLS:
            return await self._after_role_call(call, await super().call(call))
        call = mindmap_route(call)
        if (defaults := READ_DEFAULTS.get(call.spec.name)) is not None:
            call = call.with_arguments({**defaults, **call.arguments})
        if whole:
            return await self._read_whole(call)
        if call.spec.name == "spec_pull":
            return RawResponse.from_value(await spec_pull(self.ctx.http, self.cfg, call.arguments))
        local = {
            "plan_steps_push": plan_steps_push,
            "plan_export": plan_export,
            "plan_questions_ask": plan_questions_ask,
        }.get(call.spec.name)
        if local is not None:
            return RawResponse.from_value(await local(self.ctx.http, self.cfg, call.arguments))
        if call.spec.name == "spec_push":
            return RawResponse.from_value(await spec_push(self.ctx.http, self.cfg, call.arguments))
        if keep_chain:
            call = await self._keep_chain(call)
        if call.spec.name == "session_discard" and not call.arguments.get("force"):
            # Send force only when set: a plain discard keeps the unchanged route.
            call = call.with_arguments({k: v for k, v in call.arguments.items() if k != "force"})
        if call.spec.name == "history_search":
            call = call.with_arguments({"limit": HISTORY_SEARCH_LIMIT, **call.arguments})
            return self._with_cursor(await super().call(call))
        if call.spec.name == "sessions_admin_list":
            return self._compact_sessions(await self._read_whole(call))
        if call.spec.name == "session_events":
            call = call.with_arguments({"limit": SESSION_EVENTS_LIMIT, **call.arguments})
            return self._compact_events(await self._read_whole(call))
        if call.spec.name == "chat_history":
            call = call.with_arguments({"limit": CHAT_HISTORY_LIMIT, **call.arguments})
            return self._compact_events(await self._read_whole(call), "messages")
        if call.spec.name == "task_list":
            call = call.with_arguments({"limit": TASK_LIST_LIMIT, **call.arguments})
            return self._fit_tasks(call.spec.name, await self._read_whole(call))
        if call.spec.name == "project_chat_read":
            call = call.with_arguments({"limit": PROJECT_CHAT_READ_LIMIT, **call.arguments})
        if call.spec.name == "task_get":
            view, call = self._task_get_window(call)
            return self._fit_tasks(call.spec.name, await self._read_whole(call), view)
        if call.spec.name == "plan_step_next":
            call = call.with_arguments({"claim": False, **call.arguments})
            return self._next_step(await super().call(call))
        if call.spec.name in ACKS:
            return self._ack(call.spec.name, await self._read_whole(call))
        if call.spec.name not in CREDENTIAL_TOOLS or key not in _ISSUING_ACTIONS:
            return await super().call(call)
        # An issued credential goes to ``to_file`` or nowhere: it never reaches the result.
        args = dict(call.arguments)
        target = args.pop("to_file", None)
        overwrite = args.pop("overwrite", False) is True
        if target is not None:
            target = validate_to_file(target, secrets_root(self.cfg.secrets_dir), overwrite)
        headers = dict(await self.credentials(call))
        if target is not None:
            headers["X-Orch-Tool"] = "local"
        raw = await execute_binding(
            self.ctx.http,
            call.with_arguments(args),
            headers=headers,
            max_bytes=self.ctx.response_budget_chars * 4 + 1,
        )
        try:
            body = raw.json()
        except ValueError:
            return raw
        if not isinstance(body, dict):
            return raw
        credential = body.pop("credential", None)
        if target is not None:
            written: dict[str, Any] = {"written": False}
            value = credential.get("value") if isinstance(credential, dict) else None
            if isinstance(value, str) and value:
                write_credential(target, value, overwrite)
                written = {
                    "written": True,
                    "key": str(credential.get("key", "")),
                    "bytes": len(value.encode("utf-8")),
                }
            body["to_file"] = written
        return RawResponse.from_value(body)

    async def _keep_chain(self, call: ToolCall) -> ToolCall:
        """The schedule PUT replaces every field: resend the stored chain links and session
        overrides when omitted."""
        binding = dataclasses.replace(call.spec.http, method="GET", body=None)
        get = dataclasses.replace(
            call,
            spec=dataclasses.replace(call.spec, http=binding),
            arguments={"schedule_id": call.arguments["schedule_id"]},
        )
        raw = await execute_binding(self.ctx.http, get, headers=await self.credentials(get))
        try:
            current = raw.json()
        except ValueError:
            return call
        if not isinstance(current, dict):
            return call
        kept = {}
        links = current.get("then_schedule_ids")
        if "then_schedule_ids" not in call.arguments and isinstance(links, list):
            kept["then_schedule_ids"] = links
        overrides = current.get("session_overrides")
        if "session_overrides" not in call.arguments and isinstance(overrides, dict):
            kept["session_overrides"] = overrides
        return call.with_arguments({**call.arguments, **kept})

    async def _read_whole(self, call: ToolCall) -> RawResponse:
        """Read an answer the plugin shrinks itself: the default read cap is the output budget
        in bytes and would cut it into invalid JSON."""
        return await execute_binding(
            self.ctx.http, call, headers=await self.credentials(call), max_bytes=_LARGE_READ_CAP
        )

    @staticmethod
    def _task_get_window(call: ToolCall) -> tuple[str, ToolCall]:
        """Split ``view`` off and ask the taskboard only for the events and comments it shows."""
        args = dict(call.arguments)
        view = args.pop("view", "summary")
        events = {"summary": SUMMARY_EVENTS, "events": TASK_WINDOW_DEFAULT}.get(view, 0)
        comments = TASK_WINDOW_DEFAULT if view == "comments" else 0
        shown = {"events_limit": events, "comments_limit": comments}
        if events:
            shown["events_limit"] = args.get("events_limit", events)
        if comments:
            shown["comments_limit"] = args.get("comments_limit", comments)
        for name, used in (("events_before", events), ("comments_before", comments)):
            if used and name in args:
                shown[name] = args[name]
        return view, call.with_arguments({"key": args["key"], **shown})

    def _fit_tasks(self, name: str, raw: RawResponse, view: str = "summary") -> RawResponse:
        """Fit a task answer (or compact a task_list page) into the output budget: the task
        tools declare output schemas, so any-mcp refuses an over-budget answer instead of
        cutting it."""
        try:
            value = raw.json()
        except ValueError:
            return raw
        if name == "task_list":
            shaped = summarize_tasks(value)
        elif isinstance(value, dict):
            shaped = fit_task(task_view(value, view), self.ctx.response_budget_chars)
        else:
            return raw
        return raw if shaped is value else RawResponse.from_value(shaped)

    @staticmethod
    def _next_step(raw: RawResponse) -> RawResponse:
        """204 means no step is ready: answer a value instead of an empty body."""
        if raw.status == 204:
            return RawResponse.from_value({"step": None, "message": "no ready step"})
        return raw

    @staticmethod
    def _ack(name: str, raw: RawResponse) -> RawResponse:
        """Answer a write with a short confirmation instead of the whole task."""
        try:
            value = raw.json()
        except ValueError:
            return raw
        if not isinstance(value, dict):
            return raw
        return RawResponse.from_value(ACKS[name](value))

    def _compact_sessions(self, raw: RawResponse) -> RawResponse:
        """Shrink the session list to summaries and keep it inside the output budget."""
        try:
            sessions = raw.json()
        except ValueError:
            return raw
        if not isinstance(sessions, list):
            return raw
        shaped = fit_sessions(summarize_sessions(sessions), self.ctx.response_budget_chars)
        return RawResponse.from_value(shaped)

    def _compact_events(self, raw: RawResponse, key: str = "events") -> RawResponse:
        """Keep the newest events (or chat messages, ``key``) of a page inside the output budget."""
        try:
            page = raw.json()
        except ValueError:
            return raw
        shaped = fit_events(page, self.ctx.response_budget_chars, key=key)
        return raw if shaped is page else RawResponse.from_value(shaped)

    @staticmethod
    def _with_cursor(raw: RawResponse) -> RawResponse:
        """Wrap a history page as ``{next_before_id, sessions}``: the relay filters a page after
        paging, so a page can be short or empty while more rows exist, and the cursor travels
        only in a response header. The cursor goes first: any-mcp cuts an over-budget tool text
        at its tail, and a cursor behind a large page would be cut with it."""
        try:
            page = raw.json()
        except ValueError:
            return raw
        if not isinstance(page, list):
            return raw
        header = next((v for k, v in raw.headers.items() if k.lower() == _NEXT_CURSOR_HEADER), "")
        cursor = int(header) if header.isascii() and header.isdigit() else None
        return RawResponse.from_value({"next_before_id": cursor, "sessions": page})

    async def on_error(self, call: ToolCall, exc: Exception) -> ToolResult:  # noqa: C901, PLR0912
        if isinstance(exc, SecretResolveError):
            return secret_error_result(exc, call.spec.name)
        if isinstance(exc, SpecLocalError):
            text = f"{call.spec.name} failed: {exc}"
            return ToolResult(
                text=text, structured={"error": {"kind": "spec", "message": text}}, is_error=True
            )
        secrets = [self.cfg.token]
        if not isinstance(exc, UpstreamError):
            return error_result(exc, plugin=self.ctx.name, secrets=secrets)
        status = exc.response.status
        code, message, extra, lists = None, "", {}, []
        try:
            error = exc.response.json().get("error")
            if isinstance(error, dict):
                code = error.get("code")
                message = str(error.get("message") or "")
                if error.get("proposable") is True:
                    extra["proposable"] = True
                fields = error.get("fields")
                if isinstance(fields, list) and all(isinstance(f, str) for f in fields):
                    extra["fields"] = fields
                for key, label in (("waiting_on", "waiting on"), ("missing", "reasons")):
                    items = error.get(key)
                    if isinstance(items, list) and all(isinstance(i, str) for i in items):
                        extra[key] = items
                        lists.append((label, [" ".join(i.split()) for i in items]))
                rejects = error.get("rejects")
                if isinstance(rejects, int) and not isinstance(rejects, bool):
                    extra["rejects"] = rejects
                if code in _INLINE_MISSING and isinstance(extra.get("missing"), list):
                    message += f" [missing: {', '.join(extra['missing'][:_MISSING_INLINE_ITEMS])}]"
                decisions = error.get("decisions")
                if isinstance(decisions, list) and all(isinstance(d, dict) for d in decisions):
                    extra["decisions"] = decisions
                    message += "".join(
                        f" [{d.get('task')} decision {d.get('id')}: {d.get('question')}]"
                        for d in decisions
                    )
        except Exception:
            pass
        if not isinstance(code, str) or not code:
            return error_result(exc, plugin=self.ctx.name, secrets=secrets)
        text = f"orchestrator error {code}" + (f": {message}" if message else "")
        text = " ".join(text.split())
        tail = ""
        if len(text) > _ERROR_LIMIT:
            for label, items in lists:
                if items:
                    more = f", +{len(items) - _TAIL_ITEMS} more" if len(items) > _TAIL_ITEMS else ""
                    tail += f" [{label}: {', '.join(items[:_TAIL_ITEMS])}{more}]"
            text = text[:_ERROR_LIMIT] + tail[:_TAIL_LIMIT]
        text = redact(text, secrets)
        text += " (proposable: true)" if extra.get("proposable") else ""
        text += f" (HTTP {status})"
        error_body = {"kind": "upstream", "code": code, "message": text, "status": status, **extra}
        return ToolResult(text=text, structured={"error": error_body}, is_error=True)

    def _descriptions(self) -> dict[str, str]:
        """The description of every tool; a hive agent gets its role line on the hive tools."""
        cfg = self.cfg
        out = dict(DESCRIPTIONS)
        if cfg.hive:
            for name in HIVE_TOOLS:
                out[name] = hive_description(name, cfg.agent, cfg.slug, cfg.max_replicas)
        return out

    async def load_tools(self) -> Sequence[ToolSpec]:
        """Every tool, narrowed to the role list of this pod when the config names lists; the
        role is re-read once it is older than ROLE_TTL (the periodic reload runs as often)."""
        specs = self._all_tools()
        if not self._role_lists():
            return specs
        read_at = self._role_read_at
        if read_at is None or time.monotonic() - read_at >= ROLE_TTL:
            self._set_role(await self._read_role())
        return self._listed(specs)

    def _all_tools(self) -> list[ToolSpec]:
        text = self._descriptions()
        base = self.cfg.base_url

        def spec(
            name: str,
            method: str,
            path: str,
            schema: dict[str, Any],
            body: str | None = None,
            query: tuple[str, ...] = (),
        ) -> ToolSpec:
            return ToolSpec(
                name=name,
                description=text[name],
                input_schema=schema,
                http=HttpBinding(method, f"{_BASE}{path}", query=query, body=body, base_url=base),
            )

        admin = [
            ToolSpec(
                name=r.name,
                description=r.description,
                input_schema=r.schema,
                http=HttpBinding(
                    r.method, f"{_BASE}{r.path}", query=r.query, body=r.body, base_url=base
                ),
            )
            for r in ADMIN_TOOLS
        ]
        return [
            *admin,
            *(m.spec(text.get(m.name)) for m in _MERGED.values()),
            *task_tools(base),
            *spec_tools(base),
            *plan_tools(base),
            *local_plan_specs(base),
            *local_spec_specs(base),
            *project_chat_tools(base),
            *mindmap_tools(base),
            spec(
                "activity",
                "GET",
                "/activity",
                _schema(
                    {
                        "agent": {"type": "string", "description": "Pod name; omitted: all."},
                        "limit": {"type": "integer", "minimum": 1, "maximum": 200},
                    }
                ),
                query=("agent", "limit"),
            ),
            spec("sessions_list", "GET", "/sessions", _schema({})),
            spec(
                "session_send",
                "POST",
                "/sessions/{slug}/messages",
                _schema(
                    {
                        "slug": {"type": "string", "description": "Slug of the target session."},
                        "text": {"type": "string", "minLength": 1},
                        "handled": HANDLED,
                    },
                    ["slug", "text"],
                ),
                "*",
            ),
            spec(
                "self_close",
                "POST",
                "/close",
                _schema(
                    {
                        "reason": {"type": "string", "minLength": 1, "maxLength": 500},
                        "handled": HANDLED,
                    },
                    ["reason"],
                ),
                "*",
            ),
        ]
