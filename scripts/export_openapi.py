"""Exports the current OpenAPI schema to openapi.json at the repo root.

Used both for local doc generation and by CI's additive-only contract check
(scripts/check_openapi_additive.py) -- design.md D9: "OpenAPI generated from
code and treated as a published contract (CI diff check against
additive-only rule)."
"""

import json
from pathlib import Path

from percival.app import create_app

OUTPUT_PATH = Path(__file__).resolve().parent.parent / "openapi.json"


def main() -> None:
    schema = create_app().openapi()
    OUTPUT_PATH.write_text(json.dumps(schema, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"Wrote {OUTPUT_PATH}")


if __name__ == "__main__":
    main()
