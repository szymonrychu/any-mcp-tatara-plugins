"""``render_pdf``: a workdir .html or .md file to a .pdf next to it, with a pure-pip renderer
(markdown + xhtml2pdf, as the pill skill does), no browser or system libraries."""

from __future__ import annotations

import os
from pathlib import Path

from .paths import ToolRefusal, confine

_CSS = (
    "@page { size: A4; margin: 20mm; } body { font-family: Helvetica; font-size: 11pt; } "
    "pre, code { font-family: Courier; font-size: 9pt; } "
    "table { border-collapse: collapse; } td, th { border: 0.5pt solid #888; padding: 3pt; }"
)
_MD_EXTENSIONS = ["tables", "fenced_code", "sane_lists"]
_SOURCE_SUFFIXES = {".html": False, ".htm": False, ".md": True}


def _document(src: Path) -> str:
    text = src.read_text(encoding="utf-8")
    if not _SOURCE_SUFFIXES[src.suffix.lower()]:
        return text
    import markdown

    body = markdown.markdown(text, extensions=_MD_EXTENSIONS)
    return f"<html><head><style>{_CSS}</style></head><body>{body}</body></html>"


def render_pdf(root: str, path: str, out: str | None) -> dict[str, object]:
    """Render ``path`` (inside ``root``) to ``out`` (default: same name, ``.pdf``)."""
    src = Path(confine(path, root))
    if src.suffix.lower() not in _SOURCE_SUFFIXES:
        raise ToolRefusal("source_type_invalid: give a .html, .htm or .md file")
    if not src.is_file():
        raise ToolRefusal("source_not_found")
    target = Path(confine(out, root)) if out else src.with_suffix(".pdf")
    if target.suffix.lower() != ".pdf":
        raise ToolRefusal("out_type_invalid: the output must be a .pdf file")
    from xhtml2pdf import pisa
    from xhtml2pdf.config.resources import ResourceAccessPolicy

    target.parent.mkdir(parents=True, exist_ok=True)
    # Local images only, from the source directory; no network.
    policy = ResourceAccessPolicy(allow_remote=False, base_dir=src.parent)
    with target.open("wb") as fh:
        result = pisa.CreatePDF(
            _document(src), dest=fh, encoding="utf-8", path=str(src), resource_policy=policy
        )
    if result.err:
        target.unlink(missing_ok=True)
        raise ToolRefusal("render_failed")
    return {"path": os.path.relpath(target, root), "bytes": target.stat().st_size}
