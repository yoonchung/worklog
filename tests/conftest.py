import os
import sys
from pathlib import Path

from cryptography.fernet import Fernet

ROOT = Path(__file__).resolve().parent.parent
# app/ imports pipeline modules from scripts/ by bare name (e.g. `import fetch`).
for p in (ROOT, ROOT / "scripts"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

# Test-only secrets and GitHub App settings. Set before app modules are
# imported; load_dotenv() never overrides variables that are already set, so
# the real .env values aren't used by the tests.
os.environ["FERNET_KEY"] = Fernet.generate_key().decode()
os.environ["SESSION_SECRET_KEY"] = "test-session-secret"
os.environ["GITHUB_APP_CLIENT_ID"] = "Iv1.testclient"
os.environ["GITHUB_APP_CLIENT_SECRET"] = "test-secret"
os.environ["GITHUB_APP_SLUG"] = "worklog-test"
os.environ["DATABASE_URL"] = "sqlite://"


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_in_memory_caches():
    """Module-level caches would otherwise leak between tests."""
    import app.repos as repos

    repos._accessible_cache.clear()
    yield
    repos._accessible_cache.clear()
