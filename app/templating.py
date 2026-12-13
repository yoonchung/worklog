"""The one Jinja2Templates instance every route renders with."""
import hashlib
import re
from pathlib import Path

from fastapi.templating import Jinja2Templates
from markupsafe import Markup, escape

ROOT = Path(__file__).resolve().parent.parent
STATIC_DIR = ROOT / "static"

templates = Jinja2Templates(directory=str(ROOT / "templates"))


def _asset_version(name: str) -> str:
    """Short content hash, appended as ?v=… so browsers refetch a stylesheet
    as soon as it changes instead of serving a stale cached copy."""
    try:
        return hashlib.sha256((STATIC_DIR / name).read_bytes()).hexdigest()[:10]
    except FileNotFoundError:
        return "0"


class _AssetVersion:
    """Renders as the asset's content hash, recomputed when the file changes,
    so an edited stylesheet is picked up without restarting the server."""

    def __init__(self, name: str):
        self.name = name
        self._mtime = None
        self._value = "0"

    def __str__(self) -> str:
        try:
            mtime = (STATIC_DIR / self.name).stat().st_mtime_ns
        except FileNotFoundError:
            return "0"
        if mtime != self._mtime:
            self._mtime, self._value = mtime, _asset_version(self.name)
        return self._value

    def __len__(self) -> int:
        return len(str(self))


templates.env.globals["css_version"] = _AssetVersion("app.css")


_PLACEHOLDER = re.compile(r"\[[^\[\]]{1,40}\]")


def highlight_placeholders(text: str) -> Markup:
    """Escape text, then wrap "[X%]"-style placeholders in <mark> so they stand out."""
    escaped = str(escape(text or ""))
    return Markup(_PLACEHOLDER.sub(lambda m: f'<mark class="placeholder">{m.group(0)}</mark>', escaped))


templates.env.filters["placeholders"] = highlight_placeholders


def break_after_slash(text: str) -> Markup:
    """Escape text and allow a line break after each "/" (owner/repo on narrow screens)."""
    return Markup(str(escape(text or "")).replace("/", "/<wbr>"))


templates.env.filters["wbr_slash"] = break_after_slash
