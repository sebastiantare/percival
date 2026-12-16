"""Plan 2026-11-22 section 3.3 rule 1: no model id in code outside the model
catalog. Scans every string literal in src/percival/**/*.py except under
aimodels/ (the catalog itself). Comments and docstrings are not scanned --
they may name models when explaining history; only values code could act
on count."""

import ast
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src" / "percival"
CATALOG_DIR = SRC / "aimodels"
KNOWN_MODEL_IDS = (
    "whisper-1",
    "gpt-4o-mini-transcribe",
    "gpt-transcribe",
    "gpt-live-transcribe",
    "claude-",
)


def _docstring_nodes(tree: ast.Module) -> set[int]:
    ids: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            body = node.body
            if (
                body
                and isinstance(body[0], ast.Expr)
                and isinstance(body[0].value, ast.Constant)
                and isinstance(body[0].value.value, str)
            ):
                ids.add(id(body[0].value))
    return ids


def _offending_literals(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    docstrings = _docstring_nodes(tree)
    hits = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and id(node) not in docstrings
        ):
            for model_id in KNOWN_MODEL_IDS:
                if model_id in node.value:
                    hits.append(f"{path.relative_to(SRC)}:{node.lineno}: {node.value!r}")
    return hits


def test_no_model_ids_in_code_outside_the_catalog() -> None:
    offenders = [
        hit
        for path in sorted(SRC.rglob("*.py"))
        if CATALOG_DIR not in path.parents
        for hit in _offending_literals(path)
    ]

    assert offenders == [], (
        "Model ids belong in src/percival/aimodels/default_models.toml; code asks for a role "
        "(get_asr_batch(), get_asr_realtime(), resolve_llm()). Found:\n" + "\n".join(offenders)
    )


def test_guard_catches_a_literal(tmp_path: Path) -> None:
    sample = tmp_path / "sample.py"
    sample.write_text(
        '"""Docstring may mention whisper-1."""\n'
        "# so may a comment: gpt-transcribe\n"
        'MODEL = "gpt-live-transcribe"\n'
        'label = f"model={"claude-x"}"\n',
        encoding="utf-8",
    )
    tree = ast.parse(sample.read_text(encoding="utf-8"))
    docstrings = _docstring_nodes(tree)
    literals = [
        n.value
        for n in ast.walk(tree)
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and id(n) not in docstrings
    ]

    assert "gpt-live-transcribe" in literals
    assert "claude-x" in literals
    assert all("whisper-1" not in v for v in literals)
