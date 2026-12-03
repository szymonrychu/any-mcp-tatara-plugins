"""Behaviour of the openwebui tools against a faked orchestrator relay."""

from __future__ import annotations

import base64
import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from any_mcp_tatara_openwebui import OpenwebuiPlugin

from any_mcp.testing import PluginHarness

pytestmark = pytest.mark.critical

TOKEN = "tok-for-tests"
TOOLS = {
    f"openwebui_{n}"
    for n in (
        "post",
        "update",
        "read",
        "buttons",
        "attach",
        "artifact_put",
        "render_pdf",
        "channel",
    )
}


class Relay:
    """Records every request; answers like the connector service listener."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.fail: tuple[int, str] | None = None

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail:
            status, text = self.fail
            return httpx.Response(status, json={"error": {"code": text, "message": TOKEN}})
        path = request.url.path.removeprefix("/agent/v1/openwebui")
        if path == "/channel":
            return httpx.Response(200, json={"channel_id": "c1", "url": "https://chat/c/c1"})
        if path == "/read":
            return httpx.Response(200, json={"messages": [{"id": "m1", "text": "hi"}]})
        if path == "/artifact":
            return httpx.Response(200, json={"version": 2, "url": "https://art/a/t/2/index.html"})
        return httpx.Response(200, json={"message_id": "m9"})

    def last(self) -> tuple[str, str, Any]:
        r = self.requests[-1]
        body = json.loads(r.content) if r.content else None
        return r.method, r.url.path.removeprefix("/agent/v1/openwebui"), body


def harness(relay: Relay, workdir: Path) -> PluginHarness:
    return PluginHarness(
        OpenwebuiPlugin,
        config={
            "base_url": "http://orch.test:8081",
            "token": TOKEN,
            "session": "s-1",
            "agent": "agent-0",
            "slug": "my-session",
            "workdir": str(workdir),
        },
        name="openwebui",
        namespace="",
        transport=httpx.MockTransport(relay),
    )


async def test_exposes_the_allowed_tool_names(tmp_path: Path) -> None:
    async with harness(Relay(), tmp_path) as h:
        assert {t["name"] for t in await h.list_tools()} == TOOLS


async def test_post_sends_text_with_session_identity(tmp_path: Path) -> None:
    relay = Relay()
    async with harness(relay, tmp_path) as h:
        res = await h.call("openwebui_post", {"text": "**hello**"})
    assert not res.is_error, res.text
    assert json.loads(res.text) == {"message_id": "m9"}
    assert relay.last() == ("POST", "/post", {"text": "**hello**"})
    sent = relay.requests[0]
    assert sent.headers["authorization"] == f"Bearer {TOKEN}"
    assert sent.headers["x-orch-session"] == "s-1"


async def test_update_and_read(tmp_path: Path) -> None:
    relay = Relay()
    async with harness(relay, tmp_path) as h:
        await h.call("openwebui_update", {"message_id": "m9", "text": "v2"})
        assert relay.last() == ("POST", "/update", {"message_id": "m9", "text": "v2"})
        res = await h.call("openwebui_read", {"limit": 5, "before": "m4"})
    assert json.loads(res.text)["messages"][0]["id"] == "m1"
    last = relay.requests[-1]
    assert last.method == "GET" and last.url.path.endswith("/read")
    assert dict(last.url.params) == {"limit": "5", "before": "m4"}


async def test_buttons_post_or_change_existing(tmp_path: Path) -> None:
    relay = Relay()
    actions = [{"label": "Yes", "action_id": "yes"}, {"label": "Docs", "url": "https://x.test"}]
    async with harness(relay, tmp_path) as h:
        await h.call("openwebui_buttons", {"text": "Proceed?", "actions": actions})
        assert relay.last() == ("POST", "/post", {"text": "Proceed?", "buttons": actions})
        await h.call("openwebui_buttons", {"message_id": "m3", "actions": actions})
        assert relay.last() == ("POST", "/buttons", {"message_id": "m3", "buttons": actions})
        res = await h.call("openwebui_buttons", {"actions": actions})
    assert res.is_error and "text_required" in res.text


async def test_channel_returns_the_url(tmp_path: Path) -> None:
    relay = Relay()
    async with harness(relay, tmp_path) as h:
        res = await h.call("openwebui_channel", {})
    assert json.loads(res.text)["url"] == "https://chat/c/c1"
    assert relay.last()[:2] == ("POST", "/channel")


async def test_attach_uploads_text_and_binary_files(tmp_path: Path) -> None:
    relay = Relay()
    (tmp_path / "out").mkdir()
    (tmp_path / "out" / "notes.txt").write_text("hello")
    (tmp_path / "pic.png").write_bytes(b"\x89PNG\xff\x00")
    async with harness(relay, tmp_path) as h:
        await h.call("openwebui_attach", {"path": "out/notes.txt", "message": "see"})
        assert relay.last() == (
            "POST",
            "/attach",
            {"name": "notes.txt", "text": "hello", "message": "see"},
        )
        await h.call("openwebui_attach", {"path": "pic.png"})
    _, _, body = relay.last()
    assert base64.b64decode(body["base64"]) == b"\x89PNG\xff\x00" and "text" not in body


async def test_artifact_put_uploads_the_nested_bundle(tmp_path: Path) -> None:
    relay = Relay()
    site = tmp_path / "site"
    (site / "js").mkdir(parents=True)
    (site / "index.html").write_text("<script src=js/app.js></script>")
    (site / "js" / "app.js").write_text("console.log(1)")
    (site / ".hidden").write_text("x")
    async with harness(relay, tmp_path) as h:
        res = await h.call("openwebui_artifact_put", {"dir": "site", "title": "Demo"})
    assert not res.is_error, res.text
    assert json.loads(res.text)["url"].endswith("/2/index.html")
    method, path, body = relay.last()
    assert (method, path) == ("POST", "/artifact")
    assert {f["path"] for f in body["files"]} == {"index.html", "js/app.js"}
    assert (body["name"], body["entry"], body["announce"], body["title"]) == (
        "site",
        "index.html",
        True,
        "Demo",
    )


async def test_artifact_put_without_entry_is_refused_before_any_request(tmp_path: Path) -> None:
    relay = Relay()
    (tmp_path / "site").mkdir()
    (tmp_path / "site" / "other.html").write_text("x")
    async with harness(relay, tmp_path) as h:
        res = await h.call("openwebui_artifact_put", {"dir": "site"})
    assert res.is_error and "entry_missing" in res.text
    assert relay.requests == []


async def test_oversized_upload_is_refused_locally(tmp_path: Path) -> None:
    relay = Relay()
    (tmp_path / "big.txt").write_text("x" * (26 * 1024 * 1024))
    async with harness(relay, tmp_path) as h:
        res = await h.call("openwebui_attach", {"path": "big.txt"})
    assert res.is_error and "too_large" in res.text
    assert relay.requests == []


async def test_bundle_over_the_raw_limit_is_refused_before_any_request(tmp_path: Path) -> None:
    relay = Relay()
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("x")
    for i in range(2):
        (site / f"b{i}.bin").write_bytes(b"\xff" * (10 * 1024 * 1024))
    async with harness(relay, tmp_path) as h:
        res = await h.call("openwebui_artifact_put", {"dir": "site"})
    assert res.is_error and "too_large" in res.text and "18 MiB" in res.text
    assert relay.requests == []


@pytest.mark.parametrize("name", ["_x.txt", "a(1).pdf", "caf\u00e9.txt", ".env", "x" * 101])
async def test_attach_with_a_name_the_connector_rejects_is_refused(
    tmp_path: Path, name: str
) -> None:
    relay = Relay()
    (tmp_path / name).write_text("x")
    async with harness(relay, tmp_path) as h:
        res = await h.call("openwebui_attach", {"path": name})
    assert res.is_error and "name_invalid" in res.text
    assert relay.requests == []


async def test_artifact_default_name_from_an_invalid_dir_name_is_refused(tmp_path: Path) -> None:
    relay = Relay()
    site = tmp_path / "_site"
    site.mkdir()
    (site / "index.html").write_text("x")
    async with harness(relay, tmp_path) as h:
        bad = await h.call("openwebui_artifact_put", {"dir": "_site"})
        assert bad.is_error and "name_invalid" in bad.text and relay.requests == []
        ok = await h.call("openwebui_artifact_put", {"dir": "_site", "name": "site"})
    assert not ok.is_error, ok.text


async def test_symlinked_subdirectory_in_a_bundle_is_refused(tmp_path: Path) -> None:
    relay = Relay()
    site = tmp_path / "site"
    site.mkdir()
    (site / "index.html").write_text("x")
    (tmp_path / "elsewhere").mkdir()
    (site / "linked").symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    async with harness(relay, tmp_path) as h:
        res = await h.call("openwebui_artifact_put", {"dir": "site"})
    assert res.is_error and "symlink_refused" in res.text
    assert relay.requests == []


async def test_uploads_get_a_120s_timeout(tmp_path: Path) -> None:
    relay = Relay()
    (tmp_path / "f.txt").write_text("x")
    (tmp_path / "site").mkdir()
    (tmp_path / "site" / "index.html").write_text("x")
    async with harness(relay, tmp_path) as h:
        await h.call("openwebui_attach", {"path": "f.txt"})
        await h.call("openwebui_artifact_put", {"dir": "site"})
    assert [r.extensions["timeout"]["read"] for r in relay.requests] == [120.0, 120.0]


async def test_chat_calls_use_the_normal_timeout(tmp_path: Path) -> None:
    relay = Relay()
    async with harness(relay, tmp_path) as h:
        await h.call("openwebui_post", {"text": "x"})
    assert relay.requests[-1].extensions["timeout"]["read"] == 30.0


@pytest.mark.parametrize("name", ["note.md", "page.html"])
async def test_render_pdf_embeds_a_relative_local_image(tmp_path: Path, name: str) -> None:
    from PIL import Image

    Image.new("RGB", (8, 8), "red").save(tmp_path / "in.png")
    (tmp_path / name).write_text(
        "![x](in.png)" if name.endswith(".md") else '<html><body><img src="in.png"/></body></html>'
    )
    async with harness(Relay(), tmp_path) as h:
        res = await h.call("openwebui_render_pdf", {"path": name})
    assert not res.is_error, res.text
    pdf = (tmp_path / json.loads(res.text)["path"]).read_bytes()
    assert b"/Image" in pdf


@pytest.mark.parametrize("tool", ["openwebui_attach", "openwebui_render_pdf"])
@pytest.mark.parametrize("bad", ["/etc/passwd", "../escape.md", "a/../../escape.md"])
async def test_paths_outside_the_workdir_are_refused(tmp_path: Path, tool: str, bad: str) -> None:
    relay = Relay()
    work = tmp_path / "work"
    work.mkdir()
    async with harness(relay, work) as h:
        res = await h.call(tool, {"path": bad})
    assert res.is_error and "path_outside_workdir" in res.text
    assert relay.requests == []


async def test_symlink_out_of_the_workdir_is_refused(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    (tmp_path / "secret.txt").write_text("s")
    (work / "link.txt").symlink_to(tmp_path / "secret.txt")
    relay = Relay()
    async with harness(relay, work) as h:
        res = await h.call("openwebui_attach", {"path": "link.txt"})
    assert res.is_error and relay.requests == []


async def test_artifact_dir_outside_the_workdir_is_refused(tmp_path: Path) -> None:
    work = tmp_path / "work"
    work.mkdir()
    relay = Relay()
    async with harness(relay, work) as h:
        res = await h.call("openwebui_artifact_put", {"dir": "../"})
    assert res.is_error and relay.requests == []


@pytest.mark.parametrize(
    "name,text",
    [
        ("note.md", "# Title\n\nHello **world**\n"),
        ("page.html", "<html><body><h1>Hi</h1></body></html>"),
    ],
)
async def test_render_pdf_writes_a_pdf_in_the_workdir(tmp_path: Path, name: str, text: str) -> None:
    relay = Relay()
    (tmp_path / name).write_text(text)
    async with harness(relay, tmp_path) as h:
        res = await h.call("openwebui_render_pdf", {"path": name})
    assert not res.is_error, res.text
    out = tmp_path / json.loads(res.text)["path"]
    assert out.suffix == ".pdf" and out.read_bytes().startswith(b"%PDF-")
    assert relay.requests == []


async def test_render_pdf_rejects_other_sources(tmp_path: Path) -> None:
    (tmp_path / "a.txt").write_text("x")
    async with harness(Relay(), tmp_path) as h:
        res = await h.call("openwebui_render_pdf", {"path": "a.txt"})
    assert res.is_error and "source_type_invalid" in res.text


async def test_upstream_error_is_a_tool_error_without_the_token(tmp_path: Path) -> None:
    relay = Relay()
    relay.fail = (403, "openwebui_not_enabled")
    async with harness(relay, tmp_path) as h:
        res = await h.call("openwebui_post", {"text": "x"})
    assert res.is_error and "403" in res.text and TOKEN not in res.text
