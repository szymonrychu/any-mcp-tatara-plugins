# Openwebui plugin

Distribution `any-mcp-tatara-openwebui`, module `any_mcp_tatara_openwebui`, entry point `openwebui`
(`any_mcp_tatara_openwebui:OpenwebuiPlugin`). It gives an agent its Open WebUI session chat. Every
tool calls the orchestrator agent relay `/agent/v1/openwebui/{path}`, which forwards to the
agents-openwebui-connector service listener `/openwebui/v1/{path}`.

The tools are named `openwebui_*` themselves; the orchestrator renders the plugin entry with an empty
namespace and an allow list of those names.

Config fields (extra keys are refused): `base_url`, `token`, `session`, `agent`, `slug` (as for the
orchestrator plugin), `workdir` (default: the current directory). Every request carries
`Authorization: Bearer <token>` and `X-Orch-Session: <session>`; the token is never echoed.

| Tool | Route |
|------|-------|
| `openwebui_post(text, reply_to_id?)` | `POST /post` |
| `openwebui_update(message_id, text)` | `POST /update` |
| `openwebui_read(limit?, before?)` | `GET /read` |
| `openwebui_buttons(actions, text?, message_id?)` | `POST /post` with buttons; with `message_id`: `POST /buttons` |
| `openwebui_attach(path, message?)` | reads the workdir file, `POST /attach` (stored, link posted) |
| `openwebui_artifact_put(dir, name?, title?, entry?, announce?)` | reads the workdir directory, `POST /artifact` (new version, returns the URL) |
| `openwebui_render_pdf(path, out?)` | local: `.html`/`.md` to `.pdf` with markdown and xhtml2pdf; no request |
| `openwebui_channel()` | `POST /channel` |

File tools read and write inside the workdir only (no `..`, no symlinks). The relay caps a request
body at 256 KiB, so an attachment or bundle must fit (text files go as text, others as base64).
