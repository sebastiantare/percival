# Onboarding a clinic's report format as a Percival template

Percival returns a consultation in **the clinic's own format**: the clinic
describes its report (or EHR form) once as a template, and every session can
then be produced in exactly that shape — validated against it, with every
filled field traceable to what was said, and every empty field listed with
the reason it is empty. This guide is the playbook for turning a real format
into a template, illustrated with a realistic in-house primary-care report
(`docs/examples/informe-consulta-ambulatoria.template.json`, which the test
suite and `scripts/demo_pipeline.py` run end to end).

> Status (2026-11-23): implemented and tested end to end with scripted fake
> models only. No real model has filled a template yet; see "What is not
> verified" at the end.

## 1. What a template is

One JSON Schema (Draft 2020-12; Draft-07 also accepted) describing the
target document, plus three things attached to the schema's own properties:

| Keyword | Where | What |
| --- | --- | --- |
| `description` | every leaf field (string, number, integer, boolean — including the properties of list items) and every list | **Required.** What clinical information the field expects, in natural language ("Antecedentes familiares de diabetes mellitus: qué familiar y de qué tipo"). This is what the mapper reads to decide what goes where, so write it for a clinician. |
| `x-percival-format` | any field | Optional formatting rules (below). |
| `x-percival-source` | scalars and lists | Optional **binding**: copy the value straight from Percival's canonical clinical model, with its provenance, without asking a model (below). |

Registration rejects a field without a description (naming the field), and
any construct Percival cannot fill (naming the construct and the field).
Everything else — `title`, `enum`, `const`, `minLength`, `pattern`,
`format`, `minimum`, `maxItems`, `uniqueItems`, `additionalProperties:
false`, local `$ref`s into `$defs` — works as in any JSON Schema, and the
output is validated against it.

**Supported shape.** The root is an object. Objects declare their
`properties`. Lists hold scalars or flat objects (scalar properties only).
Nullable is `"type": ["string", "null"]` or `anyOf`/`oneOf` of a schema and
`{"type": "null"}`. **Rejected:** recursion, remote `$ref`s, other unions,
`allOf`, `not`, `if/then/else`, `patternProperties`, free-form maps
(`additionalProperties` as a schema), tuple items / `prefixItems`, lists of
lists, objects or lists inside list items, unknown keywords (a typo such as
`descripton` is caught). Keywords starting with `x-` other than
`x-percival-*` are ignored, so annotations from form-builder tools are fine.
Property names may not contain spaces, dots, brackets or quotes.

### Formatting rules (`x-percival-format`)

| Rule | Applies to | Effect |
| --- | --- | --- |
| `date` | text, list of text | `DD-MM-YYYY`, `YYYY-MM-DD`, `DD/MM/YY`… (tokens `YYYY` `YY` `MM` `DD`, any separators). A bound `session.date` is rendered with it; a value the mapper fills **must** match it (checked like the schema). |
| `timezone` | with `date` | IANA zone for the consultation date. Default: the template locale's (`es-CL` → `America/Santiago`), else UTC. |
| `join` | text | Separator when several values fill one text field (default `"; "`). |
| `unit` | number, integer, text | The unit the value must be in. A bound measurement in another unit is **not converted**: the field stays empty as `ambiguous`. Told to the mapper too. |
| `instructions` | any | Free text for the mapper ("en mayúsculas", "abreviaturas MINSAL"); not checked. |

"Text vs list" is the schema type itself: a `string` field receives one
text (several values joined), an `array` of strings one entry per value.

### Bindings (`x-percival-source`)

A bound field is filled deterministically — no model call, no cost — and
carries the exact provenance of the facts it copies. Bind whatever maps
1:1 to the canonical model; describe (and let the mapper fill) whatever
needs judgement: narrative, client-specific groupings, choosing an option.

| Source | Gives |
| --- | --- |
| `chief_complaint`, `history_of_present_illness`, `personal_pathological_history`, `physical_examination`, `patient_education`, `plan.tests_ordered`, `plan.non_pharmacological`, `plan.follow_up` | text facts |
| `symptoms[].name` / `.onset` / `.severity` / `.negated` | symptom facts; a denied symptom renders as "niega …" |
| `vital_signs.blood_pressure[0]` (text "128/82 mmHg"), `.systolic`, `.diastolic` | blood pressure |
| `vital_signs.heart_rate[0]` (also `respiratory_rate`, `temperature`, `oxygen_saturation`, `weight`, `height`, `blood_glucose`), `.value`, `.unit` | measurements |
| `current_medications[]`, `plan.prescribed_medications[]` with `name`, `dose`, `route`, `frequency`, `duration` | medications |
| `allergies[].substance` / `.reaction`, `no_known_allergies` | allergies |
| `family_history[].condition` / `.relative` | family history |
| `assessment[].description` | diagnoses as stated |
| `session.date` | the consultation date (session creation time, in the template's zone), formatted by `date` |
| `note.<section>` (e.g. `note.subjetivo`) | the text of that section of the session's most recent note that has it, with the section's provenance |

`[]` (or no index on a list) means every entry, `[n]` one entry. A text
field bound to several facts joins them; a number or boolean bound to
several different values is left empty as `ambiguous`. A **list of objects**
can be bound to a canonical list, each item property then bound relative to
the entry (`name`, `dose`, …; `value` when the entries are facts, e.g. a list
bound to `plan.tests_ordered`). In a bound list every item property must be
bound. Enums cannot be bound (the mapper chooses the option).

### Empty values

An empty field follows the schema: `null` when nullable, otherwise `""` /
`[]` if that validates against the field; an optional field with neither
is left out. A **required** field with no valid empty value (a
non-nullable number, boolean or enum; a string with `minLength`) is reported
as a **warning at registration**: when a consultation does not provide it,
no output can be produced (`422 template_required_field_unfilled`). Make
such fields nullable.

## 2. How a clinic describes its format (the playbook)

1. **Get the real form.** The paper or EHR form the clinic fills today, and
   two or three filled examples (de-identified).
2. **List the fields** in order, with their sections. For each one write
   down: the clinic's field name, the type (text / list / number / yes-no /
   one of a set of options / date), whether it may stay blank, and — in the
   clinician's own words — what goes in it. Ask "what would you write here
   if the patient never mentioned it?" — the answer is the empty value.
3. **Mark what maps 1:1** to the canonical model (allergies, vital signs,
   prescribed medications, the consultation date…): those become bindings.
   Everything else gets a precise description.
4. **Write the JSON Schema** with Spanish property names if the clinic uses
   them; make "may stay blank" fields nullable; add format rules.
5. **Dry-run** it against the sample consultation (§4) until the output reads
   right and `unmapped_fields` contains only what the sample really lacks.
6. **Register** it; give the template name to the clinic's integration.
7. **Pilot**: generate outputs for real sessions; review `unmapped_fields`
   and `review_fields` with a clinician; refine descriptions in a new version.

## 3. The example: an in-house outpatient report

A primary-care clinic's "Informe de atención ambulatoria": date, chief
complaint, history, allergies, a physical-exam section (blood pressure,
heart rate, findings), a diagnosis section (main and others), the
prescriptions as a list, tests ordered, family history of diabetes (a
field the clinic's diabetes program requires), and the follow-up interval
as one of a fixed set of options.

```json
{
  "name": "informe-consulta-ambulatoria",
  "locale": "es-CL",
  "description": "Informe de atención ambulatoria de medicina general (formato propio de la clínica, antes una ficha en papel).",
  "accept_low_confidence": false,
  "schema": {
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "title": "Informe de atención ambulatoria",
    "type": "object",
    "additionalProperties": false,
    "required": [
      "fecha_atencion", "motivo_consulta", "anamnesis", "alergias", "examen_fisico",
      "diagnostico", "indicaciones", "examenes_solicitados",
      "antecedentes_familiares_diabetes", "proximo_control"
    ],
    "properties": {
      "fecha_atencion": {
        "type": "string",
        "description": "Fecha de la atención.",
        "x-percival-source": "session.date",
        "x-percival-format": { "date": "DD-MM-YYYY" }
      },
      "motivo_consulta": {
        "type": "string",
        "description": "Motivo de consulta, en palabras del paciente.",
        "x-percival-source": "chief_complaint"
      },
      "anamnesis": {
        "type": "string",
        "description": "Anamnesis próxima: cómo empezó y cómo ha evolucionado el cuadro actual, con los síntomas presentes y los que el paciente niega, en prosa breve."
      },
      "alergias": {
        "type": "array",
        "items": { "type": "string" },
        "description": "Alergias del paciente (sustancia o medicamento).",
        "x-percival-source": "allergies[].substance"
      },
      "examen_fisico": {
        "type": "object",
        "additionalProperties": false,
        "required": ["presion_arterial", "frecuencia_cardiaca", "hallazgos"],
        "properties": {
          "presion_arterial": {
            "type": ["string", "null"],
            "description": "Presión arterial medida en la consulta (sistólica/diastólica).",
            "x-percival-source": "vital_signs.blood_pressure[0]"
          },
          "frecuencia_cardiaca": {
            "type": ["integer", "null"],
            "description": "Frecuencia cardíaca medida en la consulta, en latidos por minuto.",
            "x-percival-source": "vital_signs.heart_rate[0]",
            "x-percival-format": { "unit": "bpm" }
          },
          "hallazgos": {
            "type": "string",
            "description": "Hallazgos del examen físico segmentario (por ejemplo, del abdomen), tanto positivos como negativos."
          }
        }
      },
      "diagnostico": {
        "type": "object",
        "additionalProperties": false,
        "required": ["principal", "otros"],
        "properties": {
          "principal": {
            "type": "string",
            "description": "Diagnóstico principal o hipótesis diagnóstica más probable planteada por el médico."
          },
          "otros": {
            "type": "array",
            "items": { "type": "string" },
            "description": "Otros diagnósticos o sospechas diagnósticas planteadas por el médico, distintas del principal."
          }
        }
      },
      "indicaciones": {
        "type": "array",
        "description": "Medicamentos indicados en esta consulta.",
        "x-percival-source": "plan.prescribed_medications",
        "items": {
          "type": "object",
          "additionalProperties": false,
          "required": ["medicamento", "dosis", "frecuencia", "duracion"],
          "properties": {
            "medicamento": { "type": "string", "description": "Nombre del medicamento.", "x-percival-source": "name" },
            "dosis": { "type": ["string", "null"], "description": "Dosis por toma.", "x-percival-source": "dose" },
            "frecuencia": { "type": ["string", "null"], "description": "Frecuencia de administración.", "x-percival-source": "frequency" },
            "duracion": { "type": ["string", "null"], "description": "Duración del tratamiento.", "x-percival-source": "duration" }
          }
        }
      },
      "examenes_solicitados": {
        "type": "array",
        "items": { "type": "string" },
        "description": "Exámenes de laboratorio o imágenes solicitados en esta consulta.",
        "x-percival-source": "plan.tests_ordered"
      },
      "antecedentes_familiares_diabetes": {
        "type": ["string", "null"],
        "description": "Antecedentes familiares de diabetes mellitus: qué familiar la tiene y de qué tipo."
      },
      "proximo_control": {
        "type": ["string", "null"],
        "enum": ["1_semana", "2_semanas", "1_mes", "3_meses", "sin_control", null],
        "description": "Plazo del próximo control indicado por el médico."
      }
    }
  }
}
```

Seven fields are bound (no model, exact provenance); six are filled by the
mapper (`anamnesis`, `examen_fisico.hallazgos`, `diagnostico.principal`,
`diagnostico.otros`, `antecedentes_familiares_diabetes`, `proximo_control`).

## 4. The calls

All under `/v1`; scopes in brackets. Responses leave out null fields.

**Try it** (nothing stored, no usage) against the bundled synthetic
consultation (a Chilean primary-care visit for epigastric pain; its
transcript is in the response):

```
POST /v1/templates/dry-run                [templates:write]
{ "draft": <the template above> }          or   { "template": "informe-consulta-ambulatoria", "version": 1 }
→ 200 { "template", "version", "builtin", "draft", "billable": false, "stored": false,
        "document": {...}, "unmapped_fields": [...], "field_provenance": [...],
        "discarded_citations": [], "warnings": [],
        "model": { "role": "llm.templates", "status": "used" | "not_needed" | "unavailable",
                   "error_code", "message", "calls" },
        "sample": { "synthetic": true, "locale", "consultation_time", "note_title", "segments": [...] } }
```

The dry-run uses the deployment's configured mapper model. When that model
cannot be called (no credentials — e.g. a development machine — or a
provider error) it still answers 200: bound fields are filled exactly as in
production, the mapper fields are listed with reason `model_unavailable`,
and `model` explains why. A dry-run on a live deployment does spend real
tokens; Percival does not meter them. A template that cannot be produced
(e.g. a required field with no empty value) answers with `document: null`
and `error`.

**Register** (a second registration under the same name creates version
2; identical content returns the existing version with 200):

```
POST /v1/templates                         [templates:write]
→ 201 { "name": "informe-consulta-ambulatoria", "version": 1, "created": true, "locale": "es-CL",
        "field_count": 13, "bound_field_count": 7, "model_field_count": 6, "warnings": [], "created_at" }
GET  /v1/templates                         [sessions:read]   built-ins + your templates (latest versions)
GET  /v1/templates/{name}?version=N        [sessions:read]   schema as registered, how each field is filled,
                                                             warnings, output_count, used
GET  /v1/templates/{name}/versions         [sessions:read]
```

A field without a description → `422 template_invalid`, e.g. `"The template
schema is invalid: field 'examen_fisico.hallazgos': has no description:
every leaf field needs a semantic description …"`, with every problem in
`details.problems` (`path`, `code`, `message`).

**Generate** for a session (from its latest completed extraction):

```
POST /v1/sessions/{session_id}/outputs     [sessions:write]
{ "template": "informe-consulta-ambulatoria" }           ("version": N optional)
→ 202 { "session_id", "output_id", "status": "queued", "job_id", "template", "template_version",
        "extraction_id", "extraction_version" }
```

Templates with mapper fields are queued (202); completion is the
`output.ready` webhook (or `output.failed`), then:

```
GET /v1/outputs/{output_id}                [sessions:read]
GET /v1/sessions/{session_id}/outputs      [sessions:read]   the session's outputs, oldest first
GET /v1/outputs/{output_id}/provenance?field=diagnostico.principal   [sessions:read]
```

Built-ins (`soap-json`, `note-text`, `full-extraction`) and templates whose
every field is bound need no model and come back inline (201, the output in
the body).

The example's output on the synthetic consultation (scripted mapper):

```json
{
  "fecha_atencion": "02-03-2026",
  "motivo_consulta": "dolor de guata",
  "anamnesis": "Dolor de guata de 4 días de evolución, sobre todo después de comer. Niega fiebre. Refiere náuseas matinales.",
  "alergias": ["penicilina"],
  "examen_fisico": { "presion_arterial": "128/82 mmHg", "frecuencia_cardiaca": 76,
                     "hallazgos": "Abdomen blando, doloroso a la palpación en epigastrio, sin signos de irritación peritoneal." },
  "diagnostico": { "principal": "Gastritis aguda", "otros": [] },
  "indicaciones": [ { "medicamento": "omeprazol", "dosis": "20 mg", "frecuencia": "una vez al día", "duracion": "por cuatro semanas" } ],
  "examenes_solicitados": ["test de aire espirado para Helicobacter pylori"],
  "antecedentes_familiares_diabetes": null,
  "proximo_control": "1_mes"
}
```

with

```json
"unmapped_fields": [
  { "path": "diagnostico.otros", "reason": "low_confidence", "source": "model" },
  { "path": "antecedentes_familiares_diabetes", "reason": "not_mentioned", "source": "model" }
],
"review_fields": ["anamnesis"]
```

## 5. Reading `unmapped_fields`

Every field left empty is listed — the output never fills a field to look
complete.

| Reason | Meaning | What to do |
| --- | --- | --- |
| `not_mentioned` | The consultation does not provide it (nothing matched the binding, or the mapper found no fact about it). The example's family history of diabetes: the patient's mother had a gastric ulcer, which is family history, but not of diabetes. | Nothing — or ask at the next visit. |
| `ambiguous` | The consultation touches it but does not settle it (contradictory facts, several different values for a bound number, a unit other than the one required, no option of an enum fits with certainty). | Review the transcript (provenance). |
| `low_confidence` | Every supporting fact is flagged `needs_review` (mumbled audio, weak grounding, low extraction confidence). In the example, "sospecha de infección por Helicobacter" was extracted with low confidence. Set `"accept_low_confidence": true` on the template to fill such fields anyway (they then appear in `review_fields`). | Review before relying on the output. |
| `invalid` | (Added to the spec's three.) The mapper's value could not be used even after one guided retry: it broke the field's schema or a format rule, was not valid JSON, cited no existing fact, or no answer came for the field. `detail` says which (`schema:enum`, `format:date`, `no_valid_citation`, `unparseable_value`, `missing_answer`). | Usually the field description or the schema is too tight; refine it in a new version. |
| `model_unavailable` | Dry-run only: the mapper could not be called. | — |

Each entry also has `source` (who decided: `binding`, `model`, `session`,
`note`, `builtin`) and an optional `detail` code. Entries for list items
look like `indicaciones[0].dosis`; an entry `indicaciones[]` with
`detail: "entry:plan.prescribed_medications[1]"` means a whole list entry
was left out.

## 6. Reading provenance

`GET /v1/outputs/{id}/provenance?field=<path>` returns, for the selected
fields (a path selects everything under it — `diagnostico`, `indicaciones`,
`indicaciones[0].dosis`):

- `fields[]`: `path`, `source`, `binding` (the field's `x-percival-source`),
  `cited_facts` (extraction fact paths, each with its transcript segment ids
  and `needs_review`), `spans` (their union), `needs_review` and
  `review_reasons` (`fact_needs_review`, `number_not_in_cited_facts`,
  `citations_discarded`);
- `unmapped_fields[]`: the selected empty fields and why;
- `segments[]`: the transcript segments behind the selected fields, in
  transcript order — what an auditor reads.

Provenance is inherited from the extraction: a field's spans are exactly the
spans of the facts it was built from, never anything the mapper claims. A
mapper value citing no existing fact is never stored. `session.date` fields
cite no fact (they come from the session record).

## 7. Versions

Templates are immutable: registering under an existing name creates the next
version, and a version never changes (the database rejects updates). Each
output records the template name and version, and the extraction (and note)
version, it was built from; outputs keep pointing at the version that
produced them. `GET /v1/templates/{name}/versions` shows which versions have
produced outputs.

## 8. What is not verified

- **No real model has filled a template.** The mapper prompt
  (`templates.map_fields@v1`, `templates.correct_fields@v1`) and its fixed
  answer schema are tested against scripted fakes only. How well a real model
  follows the descriptions, chooses enum options, respects formats on the
  first try, and resists filling "nearby" facts (the family-history case) is
  the first thing to measure with a funded key.
- Field descriptions are tenant text inserted into the prompt as data; the
  prompt tells the model to treat them as such, but this is not a security
  boundary against a malicious template author (the author is the tenant
  itself, acting on its own sessions).
- The date of `session.date` is when the session was created, which for an
  uploaded recording may be later than the consultation itself.
