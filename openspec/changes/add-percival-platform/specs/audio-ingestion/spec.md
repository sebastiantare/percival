# audio-ingestion

Consultation sessions and how audio enters the platform: real-time streaming for live consultations (presential or remote) and batch upload for recorded audio.

## ADDED Requirements

### Requirement: Consultation session lifecycle
The system SHALL manage a consultation session as the unit of work, owned by a tenant and associated with a professional reference, an optional pseudonymous patient reference, a consultation mode (`presential` | `remote`), and a locale. Sessions SHALL move through the states `created → active → processing → completed`, with `failed` and `cancelled` as terminal states reachable from any non-terminal state.

#### Scenario: Create a session
- **WHEN** an authenticated client POSTs a session with professional reference, mode, and locale
- **THEN** the system returns a session ID and session state `created`, scoped to the caller's tenant

#### Scenario: Invalid state transition rejected
- **WHEN** a client attempts to stream audio to a session in state `completed`
- **THEN** the system rejects the request with a conflict error identifying the current state

### Requirement: Real-time audio streaming
The system SHALL accept live audio over a WebSocket connection bound to an active session. Clients stream audio in chunks with monotonically increasing sequence numbers; the system SHALL acknowledge received chunks and MUST support at minimum 16 kHz mono PCM and Opus-encoded chunks.

#### Scenario: Start streaming
- **WHEN** a client opens the session's WebSocket with a valid session token and sends audio chunks
- **THEN** the system acknowledges each chunk by sequence number and the session enters state `active`

#### Scenario: Unsupported codec
- **WHEN** a client declares an unsupported audio codec during the WebSocket handshake
- **THEN** the system closes the connection with an error listing supported codecs

### Requirement: Disconnect resilience
The system SHALL allow a client to reconnect to an active session after a network interruption and resume streaming without data loss for chunks the client buffered. The system SHALL use chunk sequence numbers to detect and report gaps, and SHALL NOT fail the session on disconnect before a configurable idle timeout (default 15 minutes).

#### Scenario: Reconnect and resume
- **WHEN** a client reconnects to an active session within the idle timeout and resends buffered chunks starting from the last unacknowledged sequence number
- **THEN** the system accepts the chunks exactly once, preserves ordering, and continues transcription

#### Scenario: Idle timeout
- **WHEN** an active session receives no audio and no reconnection for longer than the idle timeout
- **THEN** the system finalizes the session with the audio received so far and marks the interruption in session metadata

### Requirement: Batch audio upload
The system SHALL accept recorded consultation audio as file upload (direct or via pre-signed URL) in at minimum WAV, MP3, M4A, OGG, and WebM formats, up to a configurable maximum duration (default 3 hours). Processing SHALL be asynchronous: the upload returns a job reference and completion is notified via webhook and queryable via the session resource.

#### Scenario: Successful upload
- **WHEN** a client uploads a supported audio file to a session
- **THEN** the system validates the format, transitions the session to `processing`, and returns 202 with the session/job reference

#### Scenario: Unsupported or corrupt file
- **WHEN** a client uploads a file that cannot be decoded as audio
- **THEN** the system rejects it with a validation error and the session remains in its prior state

### Requirement: Session control commands
The system SHALL support pause, resume, and end commands for live sessions. On `end`, the system SHALL finalize the audio stream and trigger the downstream processing pipeline.

#### Scenario: Pause suppresses capture
- **WHEN** a client sends `pause` and later `resume` during a live session
- **THEN** audio received between the two commands is discarded and the pause interval is recorded in session metadata

#### Scenario: End triggers processing
- **WHEN** a client sends `end` on an active session
- **THEN** the session transitions to `processing` and transcript finalization begins
