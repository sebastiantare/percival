"""Export the bundled synthetic consultation for the browser demo
(web/consulta.html) -- SCRIPTED CONTENT, NOT A RECORDING AND NOT MODEL OUTPUT.

In scripted mode the demo page plays the synthetic consultation aloud with
the browser's speech synthesis and streams the matching stretch of silent
audio after each line, so the fake realtime transcriber (which releases its
scripted segments by audio clock) returns each line right after it is heard.
For that the page needs every line, its timing and who says it *before* it
is "transcribed" -- the text to speak, the timing to pace the audio and the
speaker only to pick a voice.

percival.fakes.consultation.SEGMENTS stays the single source of truth for
text and timing. The speaker of each line is written by hand below: speaker
identification is not a Percival feature, and the page never shows these
labels as if they had been detected. tests/test_demo_script_asset.py fails
when the committed asset no longer matches SEGMENTS.

Usage:
    .venv\\Scripts\\python.exe scripts\\export_demo_script.py           (writes the asset)
    .venv\\Scripts\\python.exe scripts\\export_demo_script.py --check   (exit 1 if stale)
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from percival.fakes.consultation import (  # noqa: E402
    LOCALE,
    SCRIPT_DURATION_SECONDS,
    SEGMENTS,
)

ASSET = Path(__file__).resolve().parent.parent / "web" / "assets" / "consulta-ejemplo.json"

PROFESSIONAL = "profesional"
PATIENT = "paciente"

# Who says each line of SEGMENTS, in order -- hand-written, for the choice of
# a synthetic voice only.
SPEAKERS: tuple[str, ...] = (
    PROFESSIONAL,  # Buenos días, adelante, tome asiento...
    PATIENT,  # Doctor, tengo dolor de guata...
    PROFESSIONAL,  # ¿Ha tenido fiebre, vómitos o diarrea?
    PATIENT,  # Fiebre no, pero sí náuseas...
    PROFESSIONAL,  # ¿Toma algún medicamento...?
    PATIENT,  # Tomo losartán 50 mg...
    PROFESSIONAL,  # ¿Es alérgica a algún medicamento?
    PATIENT,  # Sí, a la penicilina...
    PROFESSIONAL,  # ¿Alguien en su familia...?
    PATIENT,  # Mi mamá tuvo una úlcera gástrica.
    PROFESSIONAL,  # Vamos a examinarla...
    PROFESSIONAL,  # El abdomen está blando...
    PROFESSIONAL,  # Mi impresión es una gastritis aguda...
    PROFESSIONAL,  # Le voy a indicar omeprazol...
    PROFESSIONAL,  # También le voy a pedir un test...
    PROFESSIONAL,  # Evite el café...
    PROFESSIONAL,  # Si tiene vómitos con sangre...
    PROFESSIONAL,  # Nos vemos en control en un mes...
    PATIENT,  # Muchas gracias, doctor.
)

NOTICE = (
    "Contenido simulado: consulta sintética escrita a mano para desarrollo y demostración "
    "(percival.fakes.consultation). No es una grabación ni el resultado de un modelo. "
    "El hablante de cada línea solo elige la voz sintética; Percival no identifica hablantes."
)


def build_script() -> dict[str, Any]:
    """The asset's content, derived from SEGMENTS and SPEAKERS."""
    if len(SPEAKERS) != len(SEGMENTS):
        raise SystemExit(
            f"SPEAKERS has {len(SPEAKERS)} entries but SEGMENTS has {len(SEGMENTS)}: "
            "update the speaker list in scripts/export_demo_script.py."
        )
    return {
        "notice": NOTICE,
        "source": "percival.fakes.consultation.SEGMENTS",
        "locale": LOCALE,
        "duration_seconds": SCRIPT_DURATION_SECONDS,
        "lines": [
            {
                "index": index,
                "speaker": speaker,
                "text": segment.text,
                "start_seconds": segment.start_seconds,
                "end_seconds": segment.end_seconds,
            }
            for index, (segment, speaker) in enumerate(zip(SEGMENTS, SPEAKERS, strict=True))
        ],
    }


def render() -> str:
    return json.dumps(build_script(), ensure_ascii=False, indent=2) + "\n"


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--check", action="store_true", help="Exit 1 if the asset differs from SEGMENTS."
    )
    args = parser.parse_args()
    expected = render()
    if args.check:
        current = ASSET.read_text(encoding="utf-8") if ASSET.exists() else ""
        if current != expected:
            print(f"{ASSET} is stale: run scripts/export_demo_script.py")
            raise SystemExit(1)
        print(f"{ASSET} is up to date.")
        return
    ASSET.parent.mkdir(parents=True, exist_ok=True)
    ASSET.write_text(expected, encoding="utf-8", newline="\n")
    print(f"Wrote {ASSET} ({len(SEGMENTS)} lines).")


if __name__ == "__main__":
    main()
