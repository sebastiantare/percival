"""The scripted fake providers (asr/fake_provider.py, fakes/llm_scripts.py)
and the guard that keeps them out of production. No network, no keys.

The fakes are selected like real providers, through the model catalog
(PERCIVAL_MODEL_ROLES); with PERCIVAL_ENV=prod the catalog refuses them at
startup and at every resolution."""

import json

import pytest

from percival.aimodels import ModelCatalogError, load_catalog, resolve_asr, resolve_llm
from percival.aimodels import catalog as catalog_module
from percival.asr import registry as asr_registry
from percival.asr.fake_provider import FakeBatchASRProvider, FakeRealtimeTranscriber
from percival.asr.models import TranscriptSegment
from percival.config import Settings
from percival.extraction.assembly import assemble_extraction
from percival.extraction.draft import EXTRACT_PROMPT, ExtractionDraft
from percival.extraction.grounding import CitedSegment
from percival.extraction.jobs import render_segments
from percival.extraction.schema import iter_facts
from percival.fakes.consultation import (
    FULL_TEXT,
    SCRIPT_DURATION_SECONDS,
    SCRIPTED_MODEL_ROLES,
    SEGMENTS,
    silent_wav,
)
from percival.llm import registry as llm_registry
from percival.llm.fake_provider import FakeLLMProvider
from percival.locale.packs import load_locale_pack
from percival.notes.assembly import assemble_note
from percival.notes.draft import (
    NOTE_PROMPT,
    build_draft_schema,
    negated_paths,
    parse_draft,
    render_facts,
    render_lens_sections,
)
from percival.notes.lenses import list_lenses


def _scripted_catalog(monkeypatch: pytest.MonkeyPatch, **settings: object) -> None:
    monkeypatch.setenv("PERCIVAL_MODEL_ROLES", json.dumps(SCRIPTED_MODEL_ROLES))
    catalog = load_catalog(Settings(**settings))  # type: ignore[arg-type]
    monkeypatch.setattr(catalog_module, "get_catalog", lambda: catalog)


# --- selection through the catalog ---------------------------------------------------


def test_every_role_resolves_to_a_fake_through_percival_model_roles(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scripted_catalog(monkeypatch)

    assert isinstance(asr_registry.get_asr_batch(), FakeBatchASRProvider)
    assert isinstance(asr_registry.get_asr_realtime(), FakeRealtimeTranscriber)
    extractor = llm_registry.get_llm("llm.extractor")
    assert isinstance(extractor, FakeLLMProvider)
    assert extractor.profile.key == "fake/scripted"
    # The fake needs no key: the stack runs without any.
    assert asr_registry.realtime_asr_available("pcm16", 24000) is True
    assert llm_registry.llm_credentials_configured("llm.notes") is True
    assert asr_registry.realtime_unavailable_reason("opus", 48000) == "stream_format_unsupported"


# --- production guard --------------------------------------------------------------------


def test_production_refuses_a_catalog_with_a_fake_role_at_startup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    roles = {"asr.batch": "fake/scripted-transcript"}
    monkeypatch.setenv("PERCIVAL_MODEL_ROLES", json.dumps(roles))

    with pytest.raises(ModelCatalogError) as excinfo:
        load_catalog(Settings(env="prod"))

    message = excinfo.value.message
    assert "asr.batch" in message and "fake/scripted-transcript" in message
    assert "PERCIVAL_ENV=prod" in message


def test_production_refuses_every_fake_role_and_lists_them_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PERCIVAL_MODEL_ROLES", json.dumps(SCRIPTED_MODEL_ROLES))

    with pytest.raises(ModelCatalogError) as excinfo:
        load_catalog(Settings(env="prod"))

    for role in SCRIPTED_MODEL_ROLES:
        assert repr(role) in excinfo.value.message


def test_production_loads_the_default_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("PERCIVAL_MODEL_ROLES", raising=False)
    catalog = load_catalog(Settings(env="prod", model_roles={}))
    # The fake profiles ship in the file but serve no role: allowed.
    assert "fake/scripted" in catalog.llm
    assert all(not key.startswith("fake/") for key in catalog.roles.values())


def test_resolution_refuses_a_fake_profile_in_production(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Belt and braces: even with a catalog loaded before the environment
    said prod (or built by hand), resolving a fake role fails."""
    _scripted_catalog(monkeypatch)
    monkeypatch.setattr(catalog_module, "get_settings", lambda: Settings(env="prod"))

    with pytest.raises(ModelCatalogError, match="PERCIVAL_ENV=prod"):
        resolve_asr("asr.realtime")
    with pytest.raises(ModelCatalogError, match="PERCIVAL_ENV=prod"):
        resolve_llm("llm.extractor")
    with pytest.raises(ModelCatalogError):
        asr_registry.get_asr_batch()
    with pytest.raises(ModelCatalogError):
        llm_registry.get_llm("llm.notes")


# --- fake batch ASR ----------------------------------------------------------------------


async def test_fake_batch_returns_the_scripted_consultation_scaled_to_the_audio(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scripted_catalog(monkeypatch)
    provider = asr_registry.get_asr_batch()

    result = await provider.transcribe_file(
        silent_wav(SCRIPT_DURATION_SECONDS / 2), filename="a.wav", language="es", locale="es-CL"
    )

    assert result.text == FULL_TEXT
    assert [s.text for s in result.segments] == [s.text for s in SEGMENTS]
    assert result.duration_seconds == pytest.approx(SCRIPT_DURATION_SECONDS / 2)
    assert result.segments[-1].end_seconds == pytest.approx(SCRIPT_DURATION_SECONDS / 2)
    assert result.timing_source == "provider"
    assert [s.index for s in result.segments if s.low_confidence] == [3]
    assert result.segments[0].confidence == pytest.approx(0.88)
    assert (result.provider, result.profile_key, result.price_per_minute_usd) == (
        "fake",
        "fake/scripted-transcript",
        0.0,
    )
    assert (result.locale_pack_used, result.locale_pack_fallback) == ("es-CL", False)


async def test_fake_batch_follows_the_profile_capabilities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scripted_catalog(monkeypatch)
    profile = resolve_asr("asr.batch").model_copy(
        update={"timestamps": "none", "confidence": "none"}
    )
    provider = FakeBatchASRProvider(profile=profile)

    result = await provider.transcribe_file(b"not a wav", filename="a.mp3")

    # Text-only: sentence segments with estimated timing over the script length.
    assert result.timing_source == "estimated"
    assert result.duration_seconds == SCRIPT_DURATION_SECONDS
    assert len(result.segments) > len(SEGMENTS)  # some scripted turns are two sentences
    assert all(s.confidence is None and not s.low_confidence for s in result.segments)


# --- fake realtime ASR -------------------------------------------------------------------


async def test_fake_realtime_releases_turns_on_the_audio_clock_and_flushes_at_close(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _scripted_catalog(monkeypatch)
    finals: list[TranscriptSegment] = []
    interims: list[tuple[str, str]] = []

    async def on_final(segment: TranscriptSegment) -> None:
        finals.append(segment)

    async def on_interim(item_id: str, delta: str) -> None:
        interims.append((item_id, delta))

    transcriber = asr_registry.get_asr_realtime(
        language="es", locale="es-CL", on_interim=on_interim, on_final_segment=on_final
    )
    async with transcriber:
        await transcriber.append_pcm16(b"\x00\x00" * 24000 * 5)  # 5 s: turn 0 ends at 4.2 s
        assert [s.index for s in finals] == [0]
        assert (finals[0].start_seconds, finals[0].end_seconds) == (0.0, SEGMENTS[0].end_seconds)
        await transcriber.append_pcm16(b"\x00\x00" * 24000 * 1)  # 6 s in total

    assert [s.index for s in finals] == list(range(len(SEGMENTS)))
    assert finals[-1].end_seconds == pytest.approx(6.0)
    assert len(interims) == len(SEGMENTS)
    result = transcriber.build_result()
    assert (result.timing_source, result.duration_seconds) == ("audio_clock", 6.0)
    assert result.profile_key == "fake/scripted-transcript"


# --- fake LLM scripts --------------------------------------------------------------------


def _scripted_segments() -> list[CitedSegment]:
    confidences = [s.avg_logprob < -1.0 for s in SEGMENTS]
    return [
        CitedSegment(id=f"SEG{i:02d}", index=i, text=s.text, low_confidence=confidences[i])
        for i, s in enumerate(SEGMENTS)
    ]


class _Row:
    def __init__(self, index: int, text: str) -> None:
        self.index = index
        self.text = text
        self.speaker_label = None


async def _scripted_extraction(monkeypatch: pytest.MonkeyPatch, texts: list[str]) -> object:
    _scripted_catalog(monkeypatch)
    llm = llm_registry.get_llm("llm.extractor")
    result = await llm.complete_structured(
        prompt=EXTRACT_PROMPT,
        variables={
            "locale": "es-CL",
            "segments": render_segments([_Row(i, t) for i, t in enumerate(texts)]),  # type: ignore[misc]
        },
        schema=ExtractionDraft,
    )
    return result


async def test_scripted_extraction_is_fully_grounded_on_the_scripted_transcript(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = await _scripted_extraction(monkeypatch, [s.text for s in SEGMENTS])
    assembled = assemble_extraction(
        result.output,  # type: ignore[attr-defined]
        _scripted_segments(),
        review_threshold=0.7,
        locale_pack=load_locale_pack("es-CL").pack,
    )

    assert assembled.dropped == []
    facts = list(iter_facts(assembled.extraction))
    assert len(facts) > 20
    flagged = {ref.path for ref in facts if ref.fact.needs_review}
    assert "symptoms[1].name" in flagged  # cites the low-confidence segment
    assert "assessment[1].description" in flagged  # scripted below the threshold


async def test_scripted_extraction_finds_nothing_in_another_transcript(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = await _scripted_extraction(
        monkeypatch, ["Buenas tardes.", "Vengo por un control de rutina.", "Todo bien."]
    )
    draft = result.output  # type: ignore[attr-defined]
    assert draft.chief_complaint == [] and draft.assessment == [] and draft.symptoms == []


@pytest.mark.parametrize("lens", [lens.key for lens in list_lenses()])
async def test_scripted_note_cites_only_real_facts_in_every_lens(
    monkeypatch: pytest.MonkeyPatch, lens: str
) -> None:
    extraction_result = await _scripted_extraction(monkeypatch, [s.text for s in SEGMENTS])
    clinical = assemble_extraction(
        extraction_result.output,  # type: ignore[attr-defined]
        _scripted_segments(),
        review_threshold=0.7,
        locale_pack=load_locale_pack("es-CL").pack,
    ).extraction
    lens_obj = next(item for item in list_lenses() if item.key == lens)
    facts = list(iter_facts(clinical))
    llm = llm_registry.get_llm("llm.notes")

    note_result = await llm.complete_structured(
        prompt=NOTE_PROMPT,
        variables={
            "locale": "es-CL",
            "lens_name": lens_obj.name,
            "lens_instruction": lens_obj.instruction,
            "sections": render_lens_sections(lens_obj),
            "facts": render_facts(facts, negated=negated_paths(clinical)),
        },
        schema=build_draft_schema(lens_obj),
    )
    note = assemble_note(lens_obj, parse_draft(note_result.output, lens_obj), clinical)

    assert note.discarded == []
    assert note.uncited_facts == []  # every built-in lens has a home for every kind of fact
    assert note.title == "Gastritis aguda"
    for section in note.sections:
        assert "number_not_in_cited_facts" not in section.review_reasons
        assert section.content == "" or section.provenance_spans
    subjective = " ".join(s.content for s in note.sections)
    assert "niega fiebre" in subjective  # the negation survives
