"""The one Jinja2Templates instance every route renders with."""
import hashlib
from pathlib import Path

from fastapi.templating import Jinja2Templates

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
