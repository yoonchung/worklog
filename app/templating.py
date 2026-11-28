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


templates.env.globals["css_version"] = _asset_version("app.css")


_PLACEHOLDER = re.compile(r"\[[^\[\]]{1,40}\]")


def highlight_placeholders(text: str) -> Markup:
    """Escape text, then wrap "[X%]"-style placeholders in <mark> so they stand out."""
    escaped = str(escape(text or ""))
    return Markup(_PLACEHOLDER.sub(lambda m: f'<mark class="placeholder">{m.group(0)}</mark>', escaped))


templates.env.filters["placeholders"] = highlight_placeholders
