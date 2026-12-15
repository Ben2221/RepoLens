"""Write the API schema to frontend/openapi.json (source of the TypeScript types).

    uv run python scripts/export_openapi.py           # update
    uv run python scripts/export_openapi.py --check   # CI: fail if it is out of date

After an update run ``npm run api:types`` in ``frontend/``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))

from app.core.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402

TARGET = ROOT / "frontend" / "openapi.json"


def main() -> int:
    schema = create_app(Settings(_env_file=None)).openapi()  # type: ignore[call-arg]
    text = json.dumps(schema, indent=2, sort_keys=True) + "\n"
    if "--check" in sys.argv:
        if TARGET.exists() and TARGET.read_text(encoding="utf-8") == text:
            return 0
        print("frontend/openapi.json is out of date: run scripts/export_openapi.py")
        return 1
    TARGET.write_text(text, encoding="utf-8", newline="\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
