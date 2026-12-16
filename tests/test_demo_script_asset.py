"""web/assets/consulta-ejemplo.json -- the lines the browser demo
(web/consulta.html) speaks in scripted mode -- must be exactly the bundled
synthetic consultation (percival.fakes.consultation.SEGMENTS), the single
source of truth, as exported by scripts/export_demo_script.py."""

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

from percival.fakes.consultation import SCRIPT_DURATION_SECONDS, SEGMENTS

_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT = _ROOT / "scripts" / "export_demo_script.py"
_ASSET = _ROOT / "web" / "assets" / "consulta-ejemplo.json"


@pytest.fixture
def exporter() -> ModuleType:
    spec = importlib.util.spec_from_file_location("export_demo_script_under_test", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_the_committed_asset_is_the_current_export(exporter: ModuleType) -> None:
    assert _ASSET.read_text(encoding="utf-8") == exporter.render(), (
        "web/assets/consulta-ejemplo.json is stale: run scripts/export_demo_script.py"
    )


def test_the_asset_matches_the_scripted_segments_line_by_line() -> None:
    asset = json.loads(_ASSET.read_text(encoding="utf-8"))

    assert asset["duration_seconds"] == SCRIPT_DURATION_SECONDS
    assert len(asset["lines"]) == len(SEGMENTS)
    for index, (line, segment) in enumerate(zip(asset["lines"], SEGMENTS, strict=True)):
        assert line["index"] == index
        assert line["text"] == segment.text
        assert line["start_seconds"] == segment.start_seconds
        assert line["end_seconds"] == segment.end_seconds
        assert line["speaker"] in ("profesional", "paciente")


def test_every_segment_has_a_hand_written_speaker(exporter: ModuleType) -> None:
    assert len(exporter.SPEAKERS) == len(SEGMENTS)
    # The scripted dialogue opens with the professional and ends with the patient.
    assert exporter.SPEAKERS[0] == "profesional"
    assert exporter.SPEAKERS[-1] == "paciente"
