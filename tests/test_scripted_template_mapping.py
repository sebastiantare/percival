"""The scripted template mapper (fakes/llm_scripts.py) on the onboarding
example template and the bundled synthetic consultation -- what the browser
demo (web/consulta.html) shows as "the clinic's own format" in scripted
mode. SCRIPTED CONTENT: a keyword table, not a mapper; these check that its
answers read as a clinic report and stay grounded (only the facts' own
words, every fact cited, flagged facts still flagged)."""

from jsonschema import Draft202012Validator

from percival.fakes.llm_scripts import scripted_template_mapping
from percival.fakes.sample_session import sample_session
from percival.llm.fake_provider import FakeLLMProvider
from percival.templates.engine import MappingInput, MappingOutcome, TemplateMeta, map_template
from percival.templates.spec import parse_template_schema
from tests.templates_fakes import MAP_PROMPT_NAME, onboarding_request, onboarding_schema


async def _scripted_onboarding_output() -> MappingOutcome:
    sample = sample_session()
    request = onboarding_request()
    fake = FakeLLMProvider().script(MAP_PROMPT_NAME, scripted_template_mapping)
    return await map_template(
        parse_template_schema(onboarding_schema()),
        TemplateMeta(
            name=request["name"],
            version=1,
            locale=request["locale"],
            description=request["description"],
        ),
        MappingInput(
            clinical=sample.extraction,
            consultation_time=sample.consultation_time,
            note=None,
        ),
        llm=fake,
    )


async def test_text_fields_read_as_short_prose_without_repeating_facts() -> None:
    outcome = await _scripted_onboarding_output()
    document = outcome.document

    Draft202012Validator(onboarding_schema()).validate(document)
    # The current-illness history already says "dolor de guata hace cuatro
    # días", so the symptom with its onset is not repeated; the denied
    # symptom reads as denied.
    assert document["anamnesis"] == (
        "Dolor de guata hace cuatro días, sobre todo después de comer. Niega fiebre. "
        "Náuseas en las mañanas."
    )
    assert document["examen_fisico"]["hallazgos"] == (
        "Abdomen blando, con dolor a la palpación en el epigastrio. "
        "Sin signos de irritación peritoneal."
    )
    assert document["diagnostico"]["principal"] == "gastritis aguda"


async def test_prose_fields_still_cite_every_fact_and_keep_their_review_flags() -> None:
    outcome = await _scripted_onboarding_output()
    provenance = {p.path: p for p in outcome.provenance}

    anamnesis = provenance["anamnesis"]
    assert [c.path for c in anamnesis.cited_facts] == [
        "history_of_present_illness[0]",
        "symptoms[0].name",
        "symptoms[0].onset",
        "symptoms[1].name",
        "symptoms[2].name",
        "symptoms[2].onset",
    ]
    # fiebre and náuseas come from the mumbled segment (low ASR confidence).
    assert anamnesis.needs_review
    assert anamnesis.review_reasons == ["fact_needs_review"]


async def test_empty_fields_keep_their_reasons() -> None:
    outcome = await _scripted_onboarding_output()

    unmapped = {u.path: u.reason for u in outcome.unmapped}
    assert unmapped == {
        # The only other diagnosis is flagged needs_review (low extraction
        # confidence) and the template does not accept such values.
        "diagnostico.otros": "low_confidence",
        "antecedentes_familiares_diabetes": "not_mentioned",
    }
    assert outcome.document["proximo_control"] == "1_mes"
