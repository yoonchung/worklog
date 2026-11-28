import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
# app/ imports pipeline modules from scripts/ by bare name (e.g. `import fetch`).
for p in (ROOT, ROOT / "scripts"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
