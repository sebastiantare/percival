"""Audio format validation -- specs/audio-ingestion: Batch audio upload
(WAV/MP3/M4A/OGG/WebM), Unsupported or corrupt file.

Validates by magic bytes (file signature), not just the declared
Content-Type or filename extension, which a client can get wrong or lie
about. This is a lightweight container-sniffing check, not full audio
decoding -- it catches "wrong/corrupt file" (e.g. an HTML error page saved
with a .wav extension) without needing an audio-decoding dependency
(ffmpeg/ffprobe) whose availability in the deployment environment isn't
confirmed yet. True duration validation (the spec's "up to 3 hours" limit)
is deferred to when that dependency is added; max_audio_upload_bytes in
config.py is a size-based proxy for it in the meantime.
"""

from collections.abc import Callable
from dataclasses import dataclass


class UnsupportedAudioFormatError(ValueError):
    pass


@dataclass(frozen=True)
class AudioFormat:
    extension: str
    content_type: str


def _is_wav(head: bytes) -> bool:
    return head[:4] == b"RIFF" and head[8:12] == b"WAVE"


def _is_mp3(head: bytes) -> bool:
    return head[:3] == b"ID3" or head[:2] in (b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")


def _is_m4a(head: bytes) -> bool:
    # ISO base media file format: bytes 4-8 are "ftyp"
    return len(head) >= 12 and head[4:8] == b"ftyp"


def _is_ogg(head: bytes) -> bool:
    return head[:4] == b"OggS"


def _is_webm(head: bytes) -> bool:
    return head[:4] == b"\x1a\x45\xdf\xa3"  # EBML header, also matches .mkv


_SNIFFERS: tuple[tuple[str, str, Callable[[bytes], bool]], ...] = (
    ("wav", "audio/wav", _is_wav),
    ("mp3", "audio/mpeg", _is_mp3),
    ("m4a", "audio/mp4", _is_m4a),
    ("ogg", "audio/ogg", _is_ogg),
    ("webm", "audio/webm", _is_webm),
)


def detect_audio_format(head: bytes) -> AudioFormat:
    """`head` should be at least the first ~16 bytes of the file. Raises
    UnsupportedAudioFormatError if no supported format's signature matches
    -- this is the "corrupt file" rejection path."""
    for extension, content_type, sniffer in _SNIFFERS:
        if sniffer(head):
            return AudioFormat(extension=extension, content_type=content_type)
    raise UnsupportedAudioFormatError(
        "File does not match any supported audio format (WAV, MP3, M4A, OGG, WebM) "
        "by signature."
    )
