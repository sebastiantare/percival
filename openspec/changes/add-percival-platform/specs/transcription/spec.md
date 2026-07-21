# transcription

Converting consultation audio to text: provider-agnostic ASR, Spanish-first medical accuracy, speaker diarization, streaming and batch modes.

## ADDED Requirements

### Requirement: Provider-agnostic ASR adapter
The system SHALL access all speech-to-text engines through a single internal adapter interface, with the active provider selectable by configuration (globally and overridable per tenant). At minimum one streaming-capable provider and one batch provider MUST be implemented at launch. Adding a new provider MUST NOT require changes to any component outside the adapter layer.

#### Scenario: Provider switch by configuration
- **WHEN** the configured ASR provider for a tenant is changed
- **THEN** subsequent sessions for that tenant use the new provider with no API contract change visible to clients

#### Scenario: Provider failure fallback
- **WHEN** the primary ASR provider returns errors or times out during batch transcription
- **THEN** the system retries on the configured fallback provider and records the substitution in session metadata

### Requirement: Spanish medical vocabulary accuracy
The system SHALL apply locale packs (starting with `es-CL`, sourced from Chilean drug brand names / ISP registry) containing medical terminology and drug brand-name vocabularies to bias/boost recognition, so that clinically critical terms (drug names, dosages, anatomical terms) are transcribed accurately. Locale packs SHALL be data, not code: updating a vocabulary MUST NOT require a deployment.

#### Scenario: Drug name recognized
- **WHEN** a professional says a drug name present in the active locale pack (e.g. "dexlansoprazol treinta miligramos")
- **THEN** the transcript contains the correctly spelled drug name and the dosage

#### Scenario: Locale pack selection
- **WHEN** a session is created with locale `es-CO`
- **THEN** transcription uses the `es-CO` locale pack if available, otherwise falls back to the base Spanish pack and flags the fallback in session metadata

### Requirement: Speaker diarization
The system SHALL segment the transcript by speaker, assigning stable speaker labels within a session, including in multi-speaker environments (patient companions, background voices).

#### Scenario: Two-speaker consultation
- **WHEN** a consultation involves a professional and a patient
- **THEN** each transcript segment carries a speaker label, and the same physical speaker keeps the same label throughout the session

### Requirement: Streaming transcription with interim results
For live sessions the system SHALL produce interim transcript segments while audio is still streaming, delivering them over the session WebSocket, and SHALL replace interim segments with final ones as the engine confirms them.

#### Scenario: Interim then final
- **WHEN** a client streams live audio
- **THEN** the client receives interim segments marked `partial: true` and subsequently final segments for the same time range marked `partial: false`

### Requirement: Segment metadata
Every final transcript segment SHALL carry: start/end timestamps, speaker label, per-segment confidence score, and word-level timings when the provider supplies them. Segments with confidence below a configurable threshold SHALL be flagged `low_confidence`.

#### Scenario: Low-confidence flag
- **WHEN** the ASR engine returns a segment with confidence below the threshold
- **THEN** the stored segment carries `low_confidence: true` so downstream consumers and reviewers can treat it cautiously
