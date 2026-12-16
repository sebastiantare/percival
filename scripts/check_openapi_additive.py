"""Additive-only OpenAPI contract check -- design.md D9: within a version
(/v1), only additive changes are allowed.

Compares the committed baseline (openapi.json) against a freshly generated
schema and fails if anything a client could already be relying on was
removed or tightened:

  - an existing path removed
  - an existing (path, method) operation removed
  - an existing property removed from a component schema
  - a new entry added to an existing schema's `required` list

That last check is deliberately conservative: a newly-required field is only
actually breaking for *request* schemas, not response schemas, but
component schemas are often referenced by both and this script doesn't
trace $ref usage to tell them apart. Treating every new-required as
breaking is the safe direction to err in for an automated gate; a human can
override by regenerating the baseline (`python scripts/export_openapi.py`)
if a specific case is a false positive.

This is intentionally not a full OpenAPI-semantics diff tool (e.g. it does
not check parameter-level changes, enum narrowing, or type changes) --
upgrading to a dedicated tool like `openapi-diff` is a reasonable future
step if the contract surface grows complex enough to need it.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from percival.app import create_app

BASELINE_PATH = Path(__file__).resolve().parent.parent / "openapi.json"


def _load_current_schema() -> dict[str, Any]:
    return create_app().openapi()


def _check_paths(old: dict[str, Any], new: dict[str, Any], violations: list[str]) -> None:
    old_paths = old.get("paths", {})
    new_paths = new.get("paths", {})
    for path, old_methods in old_paths.items():
        if path not in new_paths:
            violations.append(f"path removed: {path}")
            continue
        new_methods = new_paths[path]
        for method in old_methods:
            if method not in new_methods:
                violations.append(f"operation removed: {method.upper()} {path}")


def _check_schemas(old: dict[str, Any], new: dict[str, Any], violations: list[str]) -> None:
    old_schemas = old.get("components", {}).get("schemas", {})
    new_schemas = new.get("components", {}).get("schemas", {})
    for name, old_schema in old_schemas.items():
        if name not in new_schemas:
            violations.append(f"schema removed: {name}")
            continue
        new_schema = new_schemas[name]

        old_props = set(old_schema.get("properties", {}))
        new_props = set(new_schema.get("properties", {}))
        for missing in sorted(old_props - new_props):
            violations.append(f"property removed: {name}.{missing}")

        old_required = set(old_schema.get("required", []))
        new_required = set(new_schema.get("required", []))
        for added in sorted(new_required - old_required):
            violations.append(f"new required field on existing schema: {name}.{added}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Additive-only OpenAPI contract check.")
    parser.add_argument(
        "--baseline",
        type=Path,
        default=BASELINE_PATH,
        help=(
            "Schema to compare the current app against (default: the committed "
            "openapi.json). CI passes the base branch's copy, so a pull request "
            "that regenerates the baseline cannot approve its own breaking change."
        ),
    )
    args = parser.parse_args([] if argv is None else argv)
    baseline_path: Path = args.baseline

    if not baseline_path.exists():
        print(f"No baseline at {baseline_path} yet -- nothing to compare, treating as pass.")
        return 0

    # utf-8-sig: tolerate a byte-order mark, which Windows shells add when a
    # baseline is produced with `git show ... > file`.
    old = json.loads(baseline_path.read_text(encoding="utf-8-sig"))
    new = _load_current_schema()

    violations: list[str] = []
    _check_paths(old, new, violations)
    _check_schemas(old, new, violations)

    if violations:
        print("Additive-only contract check FAILED:")
        for v in violations:
            print(f"  - {v}")
        print(
            "\nIf this is intentional (e.g. a deliberate /v2), or a false "
            "positive from this script's conservative required-field check, "
            "regenerate the baseline: python scripts/export_openapi.py"
        )
        return 1

    print("Additive-only contract check passed.")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
