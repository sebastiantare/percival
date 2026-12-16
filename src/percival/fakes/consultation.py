"""The bundled synthetic consultation -- SCRIPTED CONTENT, NOT A RECORDING
AND NOT MODEL OUTPUT.

A short Chilean primary-care consultation (epigastric pain), written by hand
for development and tests. It feeds two scripted fakes:

- the fake ASR provider (asr/fake_provider.py) returns SEGMENTS as the
  transcript of whatever audio it is given;
- the fake LLM's extraction script (fakes/llm_scripts.py) answers with
  build_extraction_draft(): every fact carries a `quote`, a phrase of the
  consultation, and cites the transcript segments that contain that phrase
  -- so the citations are right on this transcript (batch or streamed,
  whatever the segment numbering) and find nothing on any other.

The content is deliberately not perfect, so the pipeline's flags have
something to show: segment 3 has a low ASR confidence (the facts citing it
get low_asr_confidence / needs_review) and one diagnosis is given a
confidence below the review threshold (low_extraction_confidence).

Nothing here says anything about how well a real model transcribes, extracts
or writes notes.
"""

import io
import wave
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

SPOKEN_LANGUAGE = "es"
LOCALE = "es-CL"

# Every role on a scripted profile of the packaged catalog -- what
# PERCIVAL_MODEL_ROLES is set to for a run with no API key (tests,
# scripts/demo_pipeline.py). Refused when PERCIVAL_ENV=prod.
SCRIPTED_MODEL_ROLES: dict[str, str] = {
    "asr.batch": "fake/scripted-transcript",
    "asr.realtime": "fake/scripted-transcript",
    "llm.classifier": "fake/scripted",
    "llm.extractor": "fake/scripted",
    "llm.notes": "fake/scripted",
    "llm.templates": "fake/scripted",
    "llm.prediagnosis": "fake/scripted",
}


@dataclass(frozen=True)
class ScriptedSegment:
    start_seconds: float
    end_seconds: float
    text: str
    # What a provider with segment log-probabilities would report; below
    # -1.0 the ASR stage flags the segment low_confidence (asr/confidence.py).
    avg_logprob: float


SEGMENTS: tuple[ScriptedSegment, ...] = (
    ScriptedSegment(0.0, 4.2, "Buenos días, adelante, tome asiento. ¿Qué la trae por acá?", -0.12),
    ScriptedSegment(
        4.2,
        10.6,
        "Doctor, tengo dolor de guata hace cuatro días, sobre todo después de comer.",
        -0.15,
    ),
    ScriptedSegment(10.6, 13.4, "¿Ha tenido fiebre, vómitos o diarrea?", -0.10),
    # Mumbled answer: low ASR confidence on purpose.
    ScriptedSegment(13.4, 18.0, "Fiebre no, pero sí náuseas en las mañanas.", -1.25),
    ScriptedSegment(18.0, 21.0, "¿Toma algún medicamento de forma habitual?", -0.09),
    ScriptedSegment(
        21.0, 27.5, "Tomo losartán 50 mg una vez al día, porque soy hipertensa.", -0.18
    ),
    ScriptedSegment(27.5, 30.2, "¿Es alérgica a algún medicamento?", -0.08),
    ScriptedSegment(30.2, 34.0, "Sí, a la penicilina, me salen ronchas.", -0.14),
    ScriptedSegment(
        34.0, 38.1, "¿Alguien en su familia ha tenido problemas al estómago?", -0.11
    ),
    ScriptedSegment(38.1, 41.0, "Mi mamá tuvo una úlcera gástrica.", -0.16),
    ScriptedSegment(
        41.0,
        49.5,
        "Vamos a examinarla. La presión está en 128/82 y el pulso en 76 por minuto.",
        -0.13,
    ),
    ScriptedSegment(
        49.5,
        58.0,
        "El abdomen está blando, con dolor a la palpación en el epigastrio, sin signos de "
        "irritación peritoneal.",
        -0.17,
    ),
    ScriptedSegment(
        58.0,
        65.0,
        "Mi impresión es una gastritis aguda, con sospecha de infección por Helicobacter.",
        -0.20,
    ),
    ScriptedSegment(
        65.0,
        73.0,
        "Le voy a indicar omeprazol 20 mg en ayunas, una vez al día, por cuatro semanas.",
        -0.12,
    ),
    ScriptedSegment(
        73.0,
        78.5,
        "También le voy a pedir un test de aire espirado para Helicobacter pylori.",
        -0.15,
    ),
    ScriptedSegment(
        78.5, 84.0, "Evite el café, el alcohol y las comidas muy condimentadas.", -0.10
    ),
    ScriptedSegment(
        84.0,
        91.0,
        "Si tiene vómitos con sangre o deposiciones negras, consulte de inmediato en urgencias.",
        -0.12,
    ),
    ScriptedSegment(
        91.0, 95.5, "Nos vemos en control en un mes con el resultado del examen.", -0.09
    ),
    ScriptedSegment(95.5, 97.5, "Muchas gracias, doctor.", -0.07),
)

SCRIPT_DURATION_SECONDS = SEGMENTS[-1].end_seconds
FULL_TEXT = " ".join(segment.text for segment in SEGMENTS)


def silent_wav(seconds: float = SCRIPT_DURATION_SECONDS, *, sample_rate: int = 8000) -> bytes:
    """A mono 16-bit WAV of silence: the stand-in "recording" uploaded with
    the fake ASR (which ignores the audio but scales the scripted timings to
    its length). There is no real audio of this consultation."""
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(b"\x00\x00" * round(seconds * sample_rate))
    return buffer.getvalue()

# Facts below this confidence are flagged needs_review by the extraction
# stage (Settings.extraction_review_confidence_threshold defaults to 0.7).
_CONFIDENT = 0.93
_UNSURE = 0.62

Cite = Callable[[str], list[int]]


def build_extraction_draft(cite: Cite) -> dict[str, Any]:
    """The ExtractionDraft (extraction/draft.py) the scripted extractor
    returns. `cite(quote)` gives the reference numbers of the transcript
    segments containing `quote`; a fact whose quote is found nowhere is
    left out (and an item whose main fact is missing is left out whole)."""

    def fact(
        text: str, quote: str | None = None, *, confidence: float = _CONFIDENT
    ) -> dict[str, Any] | None:
        cites = cite(quote or text)
        if not cites:
            return None
        return {"text": text, "cites": cites, "confidence": confidence, "uncertain": False}

    def at_most_one(entry: dict[str, Any] | None) -> list[dict[str, Any]]:
        return [entry] if entry is not None else []

    def present(*entries: dict[str, Any] | None) -> list[dict[str, Any]]:
        return [entry for entry in entries if entry is not None]

    def measurement(value: float, unit: str, quote: str) -> dict[str, Any] | None:
        cites = cite(quote)
        if not cites:
            return None
        return {
            "value": value,
            "unit": unit,
            "cites": cites,
            "confidence": _CONFIDENT,
            "uncertain": False,
        }

    def blood_pressure(systolic: float, diastolic: float, quote: str) -> dict[str, Any] | None:
        cites = cite(quote)
        if not cites:
            return None
        return {
            "systolic": systolic,
            "diastolic": diastolic,
            "cites": cites,
            "confidence": _CONFIDENT,
            "uncertain": False,
        }

    def symptom(
        name: dict[str, Any] | None,
        *,
        negated: bool = False,
        onset: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if name is None:
            return None
        return {"name": name, "negated": negated, "onset": at_most_one(onset), "severity": []}

    def medication(
        name: dict[str, Any] | None,
        *,
        dose: dict[str, Any] | None = None,
        frequency: dict[str, Any] | None = None,
        duration: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if name is None:
            return None
        return {
            "name": name,
            "dose": at_most_one(dose),
            "route": [],
            "frequency": at_most_one(frequency),
            "duration": at_most_one(duration),
        }

    def allergy(
        substance: dict[str, Any] | None, reaction: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        if substance is None:
            return None
        return {"substance": substance, "reaction": at_most_one(reaction)}

    def family(
        condition: dict[str, Any] | None, relative: dict[str, Any] | None
    ) -> dict[str, Any] | None:
        if condition is None:
            return None
        return {"condition": condition, "relative": at_most_one(relative)}

    def diagnosis(description: dict[str, Any] | None) -> dict[str, Any] | None:
        return None if description is None else {"description": description}

    return {
        "chief_complaint": at_most_one(fact("dolor de guata")),
        "history_of_present_illness": present(
            fact(
                "dolor de guata hace cuatro días, sobre todo después de comer",
                "dolor de guata hace cuatro días",
            )
        ),
        "symptoms": present(
            symptom(fact("dolor de guata"), onset=fact("hace cuatro días")),
            symptom(fact("fiebre", "fiebre no"), negated=True),
            symptom(
                fact("náuseas", "náuseas en las mañanas"),
                onset=fact("en las mañanas", "náuseas en las mañanas"),
            ),
        ),
        "vital_signs": {
            "blood_pressure": present(blood_pressure(128, 82, "128/82")),
            "heart_rate": present(measurement(76, "bpm", "pulso en 76")),
            "respiratory_rate": [],
            "temperature": [],
            "oxygen_saturation": [],
            "weight": [],
            "height": [],
            "blood_glucose": [],
        },
        "current_medications": present(
            medication(
                fact("losartán"),
                dose=fact("50 mg", "losartán 50 mg"),
                frequency=fact("una vez al día", "50 mg una vez al día"),
            )
        ),
        "allergies": present(allergy(fact("penicilina"), fact("ronchas"))),
        "no_known_allergies": [],
        "personal_pathological_history": present(fact("hipertensa", "soy hipertensa")),
        "family_history": present(family(fact("úlcera gástrica"), fact("mamá", "mi mamá"))),
        "physical_examination": present(
            fact(
                "abdomen blando, con dolor a la palpación en el epigastrio",
                "abdomen está blando",
            ),
            fact("sin signos de irritación peritoneal"),
        ),
        "assessment": present(
            diagnosis(fact("gastritis aguda")),
            diagnosis(
                fact(
                    "sospecha de infección por Helicobacter",
                    "sospecha de infección por Helicobacter",
                    confidence=_UNSURE,
                )
            ),
        ),
        "plan": {
            "prescribed_medications": present(
                medication(
                    fact("omeprazol"),
                    dose=fact("20 mg", "omeprazol 20 mg"),
                    frequency=fact("una vez al día", "en ayunas, una vez al día"),
                    duration=fact("por cuatro semanas"),
                )
            ),
            "tests_ordered": present(fact("test de aire espirado para Helicobacter pylori")),
            "non_pharmacological": present(
                fact("evitar el café, el alcohol y las comidas muy condimentadas", "evite el café")
            ),
            "follow_up": present(fact("control en un mes con el resultado del examen")),
        },
        "patient_education": present(
            fact(
                "consultar de inmediato en urgencias si tiene vómitos con sangre o "
                "deposiciones negras",
                "vómitos con sangre",
            )
        ),
    }
