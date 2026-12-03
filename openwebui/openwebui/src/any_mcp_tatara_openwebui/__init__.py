"""The openwebui plugin: an agent talks to its Open WebUI session chat through the orchestrator
relay ``/agent/v1/openwebui`` (which forwards to the agents-openwebui-connector).

Tools are named ``openwebui_*`` themselves and the plugin entry has an empty namespace. Files
(``attach``, ``artifact_put``, ``render_pdf``) are read from and written to the workdir only; a
body never enters the model's context. The relay caps a request body at 25 MiB.
"""

from __future__ import annotations

import base64
import json
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

import httpx
from httpx import USE_CLIENT_DEFAULT
from pydantic import BaseModel, ConfigDict, SecretStr, model_validator

from any_mcp.errors import UpstreamError
from any_mcp.http import read_capped
from any_mcp.plugin import Plugin
from any_mcp.types import RawResponse, ToolCall, ToolResult, ToolSpec

from .paths import ToolRefusal, confine
from .pdf import render_pdf

__all__ = ["OpenwebuiPlugin"]

_BASE = "/agent/v1/openwebui"
MAX_REQUEST_BYTES = 25 * 1024 * 1024
# Raw bytes that still fit the encoded cap: base64 grows 4/3, JSON adds a little.
MAX_RAW_BYTES = 18 * 1024 * 1024
MAX_FILES = 200
UPLOAD_TIMEOUT_SECONDS = 120.0
_ATTACH_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,99}$")
_ARTIFACT_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_READ_CAP = 1024 * 1024
_ENTRY = "index.html"
_ACTION_KEYS = ("label", "action_id", "url", "context")


class OpenwebuiConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    base_url: str
    token: SecretStr
    session: str
    agent: str
    slug: str
    workdir: str | None = None

    @model_validator(mode="after")
    def _default_workdir(self) -> OpenwebuiConfig:
        if self.workdir is None:
            self.workdir = os.getcwd()
        return self


def _schema(properties: dict[str, Any], required: Sequence[str] = ()) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = list(required)
    return schema


_TEXT = {"type": "string", "maxLength": 32000}
_MESSAGE_ID = {"type": "string", "minLength": 1, "description": "Message id from post or read."}
_ACTIONS = {
    "type": "array",
    "minItems": 1,
    "maxItems": 30,
    "description": "Buttons. A click reaches you as a message with its action_id.",
    "items": {
        "type": "object",
        "properties": {
            "label": {"type": "string", "minLength": 1, "maxLength": 200},
            "action_id": {"type": "string", "maxLength": 100},
            "url": {"type": "string", "maxLength": 2048, "description": "Link button."},
            "context": {"type": "object"},
        },
        "required": ["label"],
        "additionalProperties": False,
    },
}
_WRITE = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False}
_READ = {**_WRITE, "readOnlyHint": True, "idempotentHint": True}

_DESCRIPTIONS = {
    "post": "Post a markdown message to the user in the session's Open WebUI chat channel. "
    "Returns {message_id}.",
    "update": "Replace the text of a message you posted (message_id from post).",
    "read": "Read recent messages of the chat channel, newest page first. "
    "before: a message id to page back from.",
    "buttons": "Post a message with buttons, or with message_id set the buttons of one you "
    "posted. A click reaches you as a message carrying the action_id.",
    "attach": "Upload a workdir file (up to 18 MiB) to the chat and post a link to it. The file "
    "name must match [A-Za-z0-9][A-Za-z0-9._ -]{0,99}.",
    "artifact_put": "Upload a workdir directory (index.html plus nested html, js, css, assets) as "
    "a new version of an interactive artifact; returns its URL. announce posts the link in "
    "the chat (default true). Whole bundle up to 18 MiB of file content.",
    "render_pdf": "Render a workdir .html or .md file to a .pdf in the workdir (default: next to "
    'the source). Returns the path; send it with <chat-send files="...">.',
    "channel": "The URL of this session's Open WebUI channel (created on first use).",
}


def _tools(plugin: OpenwebuiPlugin) -> list[ToolSpec]:
    def spec(name: str, schema: dict[str, Any], hints: dict[str, bool]) -> ToolSpec:
        return ToolSpec(
            name=f"openwebui_{name}",
            description=_DESCRIPTIONS[name],
            input_schema=schema,
            annotations=hints,
            handler=getattr(plugin, f"_{name}"),
        )

    return [
        spec("post", _schema({"text": _TEXT, "reply_to_id": _MESSAGE_ID}, ["text"]), _WRITE),
        spec(
            "update",
            _schema({"message_id": _MESSAGE_ID, "text": _TEXT}, ["message_id", "text"]),
            _WRITE,
        ),
        spec(
            "read",
            _schema(
                {
                    "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                    "before": _MESSAGE_ID,
                }
            ),
            _READ,
        ),
        spec(
            "buttons",
            _schema({"text": _TEXT, "actions": _ACTIONS, "message_id": _MESSAGE_ID}, ["actions"]),
            _WRITE,
        ),
        spec(
            "attach",
            _schema(
                {
                    "path": {"type": "string", "description": "File inside the workdir."},
                    "message": {"type": "string", "maxLength": 2000, "description": "Caption."},
                },
                ["path"],
            ),
            _WRITE,
        ),
        spec(
            "artifact_put",
            _schema(
                {
                    "dir": {"type": "string", "description": "Directory inside the workdir."},
                    "name": {
                        "type": "string",
                        "pattern": r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$",
                        "description": "Artifact name; same name = new version. Default: dir name.",
                    },
                    "title": {"type": "string", "maxLength": 200},
                    "entry": {"type": "string", "description": f"Default {_ENTRY}."},
                    "announce": {"type": "boolean"},
                },
                ["dir"],
            ),
            _WRITE,
        ),
        spec(
            "render_pdf",
            _schema(
                {
                    "path": {"type": "string", "description": ".html or .md inside the workdir."},
                    "out": {"type": "string", "description": ".pdf path inside the workdir."},
                },
                ["path"],
            ),
            {**_WRITE, "idempotentHint": True},
        ),
        spec("channel", _schema({}), {**_WRITE, "idempotentHint": True}),
    ]


def _check_size(total: int) -> None:
    if total > MAX_RAW_BYTES:
        raise ToolRefusal(
            f"too_large: {total} bytes exceed the {MAX_RAW_BYTES} byte (18 MiB) upload limit"
        )


def _encode(data: bytes) -> dict[str, str]:
    try:
        return {"text": data.decode("utf-8")}
    except UnicodeDecodeError:
        return {"base64": base64.b64encode(data).decode("ascii")}


class OpenwebuiPlugin(Plugin):
    """Offer the Open WebUI session chat (post, update, read, buttons, files, artifacts)."""

    name = "openwebui"
    Config = OpenwebuiConfig
    _abstract = False

    @property
    def cfg(self) -> OpenwebuiConfig:
        config = self.ctx.config
        assert isinstance(config, OpenwebuiConfig)
        return config

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.cfg.token.get_secret_value()}",
            "X-Orch-Session": self.cfg.session,
        }

    async def credentials(self, call: ToolCall) -> Mapping[str, str]:
        return self._headers()

    async def load_tools(self) -> Sequence[ToolSpec]:
        return _tools(self)

    async def _send(
        self,
        method: str,
        path: str,
        body: Mapping[str, Any] | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        headers = self._headers()
        content = None
        if body is not None:
            content = json.dumps(body).encode()
            if len(content) > MAX_REQUEST_BYTES:
                raise ToolRefusal("too_large: the request exceeds 25 MiB")
            headers["Content-Type"] = "application/json"
        http: httpx.AsyncClient = self.ctx.http
        timeout: Any = (
            UPLOAD_TIMEOUT_SECONDS if path in ("/attach", "/artifact") else USE_CLIENT_DEFAULT
        )
        request = http.build_request(
            method,
            self.cfg.base_url.rstrip("/") + _BASE + path,
            params=params,
            content=content,
            headers=headers,
            timeout=timeout,
        )
        response = await http.send(request, stream=True)
        try:
            data = await read_capped(response, _READ_CAP)
        finally:
            await response.aclose()
        raw = RawResponse(
            response.status_code,
            dict(response.headers),
            data,
            response.headers.get("content-type", ""),
        )
        if raw.status >= 400:
            raise UpstreamError(raw)
        try:
            out = raw.json()
        except ValueError:
            return {}
        return out if isinstance(out, dict) else {"result": out}

    async def _post(self, call: ToolCall) -> dict[str, Any]:
        args = call.arguments
        body = {k: args[k] for k in ("text", "reply_to_id") if k in args}
        return await self._send("POST", "/post", body)

    async def _update(self, call: ToolCall) -> dict[str, Any]:
        args = call.arguments
        return await self._send(
            "POST", "/update", {"message_id": args["message_id"], "text": args["text"]}
        )

    async def _read(self, call: ToolCall) -> dict[str, Any]:
        params = {k: call.arguments[k] for k in ("limit", "before") if k in call.arguments}
        return await self._send("GET", "/read", params=params)

    async def _buttons(self, call: ToolCall) -> dict[str, Any]:
        args = call.arguments
        actions = [{k: a[k] for k in _ACTION_KEYS if k in a} for a in args["actions"]]
        if "message_id" in args:
            body = {"message_id": args["message_id"], "buttons": actions}
            return await self._send("POST", "/buttons", body)
        if not args.get("text"):
            raise ToolRefusal("text_required: give text, or message_id to change a message")
        return await self._send("POST", "/post", {"text": args["text"], "buttons": actions})

    async def _channel(self, call: ToolCall) -> dict[str, Any]:
        return await self._send("POST", "/channel")

    def _root(self) -> str:
        return os.path.realpath(self.cfg.workdir or os.getcwd())

    async def _attach(self, call: ToolCall) -> dict[str, Any]:
        path = Path(confine(call.arguments["path"], self._root()))
        if not path.is_file():
            raise ToolRefusal("file_not_found")
        if not _ATTACH_NAME.match(path.name):
            raise ToolRefusal(
                "name_invalid: the file name must match [A-Za-z0-9][A-Za-z0-9._ -]{0,99}; "
                "rename the file first"
            )
        _check_size(path.stat().st_size)
        data = path.read_bytes()
        body: dict[str, Any] = {"name": path.name, **_encode(data)}
        if call.arguments.get("message"):
            body["message"] = call.arguments["message"]
        return await self._send("POST", "/attach", body)

    def _bundle(self, directory: Path) -> list[dict[str, str]]:
        found: list[tuple[str, Path]] = []
        total = 0
        for root, dirs, names in os.walk(directory):
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
            if any((Path(root) / d).is_symlink() for d in dirs):
                raise ToolRefusal("symlink_refused")
            for name in sorted(names):
                full = Path(root) / name
                if name.startswith("."):
                    continue
                if full.is_symlink():
                    raise ToolRefusal("symlink_refused")
                found.append((full.relative_to(directory).as_posix(), full))
                total += full.stat().st_size
                if len(found) > MAX_FILES:
                    raise ToolRefusal(f"too_many_files: at most {MAX_FILES}")
        _check_size(total)
        return [{"path": rel, **_encode(full.read_bytes())} for rel, full in found]

    async def _artifact_put(self, call: ToolCall) -> dict[str, Any]:
        args = call.arguments
        directory = Path(confine(args["dir"], self._root()))
        if not directory.is_dir():
            raise ToolRefusal("dir_not_found")
        name = args.get("name") or directory.name
        if not _ARTIFACT_NAME.match(name):
            raise ToolRefusal(
                "name_invalid: the artifact name must match [A-Za-z0-9][A-Za-z0-9._-]{0,99}; "
                "pass name explicitly"
            )
        entry = args.get("entry") or _ENTRY
        files = self._bundle(directory)
        if entry not in {f["path"] for f in files}:
            raise ToolRefusal(f"entry_missing: {entry} is not in the directory")
        body: dict[str, Any] = {
            "name": name,
            "files": files,
            "entry": entry,
            "announce": args.get("announce", True),
        }
        if args.get("title"):
            body["title"] = args["title"]
        return await self._send("POST", "/artifact", body)

    async def _render_pdf(self, call: ToolCall) -> dict[str, Any]:
        return render_pdf(self._root(), call.arguments["path"], call.arguments.get("out"))

    async def on_error(self, call: ToolCall, exc: Exception) -> ToolResult:
        if isinstance(exc, ToolRefusal):
            text = f"{call.spec.name} failed: {exc}"
            return ToolResult(
                text=text, structured={"error": {"kind": "refused", "message": text}}, is_error=True
            )
        return await super().on_error(call, exc)
