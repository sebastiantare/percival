# Competitor Analysis: Denia Health (AI Medical Scribe, Mexico/LatAm)

> Source: transcribed live product demo (Amazon Transcribe output, `asrOutput.json`).
> Product demoed by the "Mastermind Doctor" community team. Purpose of this document:
> extract the best ideas, use cases, and product mechanics so we can design our own
> product — **Percival** — as an API-first, flexible clinical documentation platform.

---

## 1. What the product is

An AI assistant that **passively listens to a medical consultation (in person or remote), transcribes it in real time, and generates a fully structured clinical note in seconds** after the doctor presses "end consultation". No installation — it is a web app (works on phone, tablet, computer) with device handoff. Target user: individual physicians first, clinics/hospitals second.

## 2. Core feature set (observed in demo)

| # | Feature | Detail |
|---|---------|--------|
| 1 | Ambient real-time transcription | Passive listening during consultation; doctor speaks naturally; no workflow change. |
| 2 | Structured note generation | SOAP format by default ("nota SOAP"); generated in seconds; title auto-derived from consult context (e.g. "Malestar gastrointestinal"). |
| 3 | Multiple note formats | SOAP, specialty-oriented notes (e.g. regenerate the same consult as a gastroenterology note), surgical/post-op notes, emergency dictation formats, ultrasound parameter dictation. New formats added on customer request. |
| 4 | Non-clinical chatter filtering | Automatically excludes off-topic conversation (sports, personal topics, birthday party small talk) from the note. |
| 5 | **Traceability / provenance** | Every note section links back to the exact transcript segments it came from. Doctor can verify "when did he say he was allergic to penicillin?" — a major trust/anti-hallucination differentiator. |
| 6 | Pre-diagnosis module (premium) | Differential diagnoses with **evidence for / evidence against / suggested confirmatory tests** per hypothesis, plus red-flag alerts for dangerous conditions not to miss (e.g. peptic ulcer, partial intestinal obstruction). Positioned strictly as clinical decision *support* — never replaces clinical judgment. |
| 7 | Note editing | Doctor reviews/edits before sign-off. Pitch: "AI does 80% of the work, you do the remaining 20%". |
| 8 | EHR-agnostic output | "Copy note" button → paste into any EHR. No integration needed. Also: send treatment plan to patient via WhatsApp, print, sign. |
| 9 | Device handoff | Start on phone, finish on computer; no install; login like webmail. |
| 10 | Noise robustness | Claimed to work with multiple simultaneous speakers, crying children (pediatrics), OR with 8 doctors + monitor noise. |
| 11 | Vitals & physical exam dictation | Doctor can dictate vitals/exam findings during or after examining the patient; system slots them into the right note section even when mentioned out of order. |
| 12 | Consultation history | Per-doctor history of consults/transcriptions, searchable later. |
| 13 | Clinic/hospital admin panel | Per-doctor consult counts, time saved, per-specialty/area statistics. Sold as institutional visibility & planning tool. |
| 14 | Offline resilience | If internet drops, data is queued and sent on reconnect. |

## 3. Architecture & tech signals

- Runs on **AWS**; end-to-end encryption claimed.
- **Audio is NOT stored** — it is transcribed on the fly and discarded; only the transcription is retained. Voice biometrics deleted. This is both a privacy posture and a storage-cost decision.
- **Spanish-native models** ("designed for Spanish, not translated") with fine-tuning layers for Mexican/LatAm drug brand names and medical terminology. Precision on drug names (e.g. "Dexlansoprazol 30 mg") is a selling point.
- Multi-agent evaluation pattern (from their Stanford/ABC Medical Center simulation work): **two independent AI agents** each score protocol adherence (Vortex airway protocol) from the transcript, then a **third consensus agent** merges both evaluations for the human instructors. → Reusable idea: agent ensembles + consensus for quality/verification of clinical outputs.
- Notes are regenerable from the stored transcript with different templates/specialty lenses — transcript is the **ground truth**, notes are projections of it.

## 4. Compliance & consent

- Complies with Mexican norms (NOM — electronic clinical records regulation); claims usability across LatAm (Colombia, Bolivia, Peru, Argentina mentioned).
- **Patient consent is required**; doctors are told to add it to their standard consent form; patients told: "it listens, transcribes, does not record audio".
- Data protection framed as top-tier; positioning: "extremely secure".

## 5. Business model & pricing (for reference)

- Plans: **Alfa** 549 MXN/mo (~USD 30) / 80 consults; **Pro** / 120 consults; **Max** unlimited + pre-diagnosis AI module. Annual discount. 15-day free trial via WhatsApp onboarding (name + specialty + email → account provisioning).
- Institutional deals for clinics/hospitals (custom demos, admin panel, per-doctor accounts).
- ROI pitch, repeated constantly: **~10 minutes saved per consult** → 1-2 hours/day → ~20 hours/month; doctors spend **~40% of clinical time on documentation**; "pays for itself the first day"; "costs less than a daily Starbucks".
- Secondary value props: reduced **burnout / cognitive load**, restored **eye contact** with patient, better patient experience, note **standardization** across a clinic, deductible expense.

## 6. Sales/GTM observations

- Sold through a physician community (Mastermind Doctor) via live YouTube demos + WhatsApp funnel; heavy social proof ("doctors aged 75-82 use it"), "irreversible technology, in 3 years everyone will use it" framing, calculator analogy.
- Objection handling seen live: works for surgery notes, any specialty, ultrasound dictation, clinics of 6 doctors, works without EHR, needs internet (with graceful degradation), audio-not-stored privacy answer.

## 7. Gaps & opportunities for Percival (our differentiation)

Denia is a **B2C/B2B2C app**. Percival is an **API-first B2B platform**. The gaps we exploit:

1. **API-first, headless**: Denia's output escapes via copy-paste. Percival exposes REST + streaming APIs so clinics, telehealth platforms, and EHR vendors integrate transcription→note→structured-data directly into *their* products.
2. **Client-defined output templates**: customers give us *their* report/form format (their in-house clinic report, a national form, an insurer form); we return the consultation data mapped into that exact schema (JSON, HL7 FHIR, PDF-ready fields, whatever they define). Denia only offers its own predefined note formats.
3. **Structured data, not just prose**: return machine-readable fields (diagnoses w/ ICD-10/CIE-10 codes, meds w/ dosage, vitals as numbers) alongside narrative sections — enables downstream automation Denia cannot offer.
4. **Multi-tenant white-labeling**: our clients ship their own branded experience on top of Percival.
5. **Adopt their best ideas as first-class API features**: traceability (note-field → transcript-span provenance in every response), non-clinical filtering, specialty lenses, differential-diagnosis support with for/against/tests, red-flag alerts, audio non-retention mode, consent tracking.
6. **Agent ensemble + consensus** as an optional "high-assurance" processing tier for critical outputs (their simulation-evaluation architecture, productized).
7. **Spanish-first but multi-locale**: locale packs for drug brand names/terminology per country (MX, CO, PE, AR, CL...), instead of Mexico-centric.
8. **Real-time streaming API** (WebSocket) for live in-consult experiences, plus async batch API for recorded audio.
9. **Protocol-adherence scoring** (their Vortex evaluation) as a future API product for training/simulation/QA markets.

## 8. Key adopted requirements (seed list for the specs)

- Real-time + batch audio ingestion; resilient to disconnects.
- Provider-agnostic ASR with medical Spanish accuracy; diarization; noise robustness.
- Transcript = immutable ground truth; all outputs are regenerable projections with provenance spans.
- Note engine: SOAP + specialty templates + **client-custom templates** (the core flexibility requirement).
- Clinical support engine: differentials (for/against/tests), red flags — gated, opt-in, clearly advisory.
- Compliance: consent flags, audio non-retention (configurable), encryption, audit trail, data residency awareness.
- Multi-tenant API platform: API keys, per-tenant config/templates, usage metering (per-consult pricing analog), webhooks, admin/analytics endpoints (time saved, consult counts — the clinic panel, as an API).
