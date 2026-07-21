import pytest

from percival.ingestion.audio_format import UnsupportedAudioFormatError, detect_audio_format

WAV_HEAD = b"RIFF\x24\x00\x00\x00WAVEfmt "
MP3_HEAD_ID3 = b"ID3\x03\x00\x00\x00\x00\x00\x00"
MP3_HEAD_SYNC = b"\xff\xfb\x90\x00" + b"\x00" * 8
M4A_HEAD = b"\x00\x00\x00\x18ftypM4A \x00\x00\x00\x00"
OGG_HEAD = b"OggS\x00\x02\x00\x00\x00\x00\x00\x00\x00\x00"
WEBM_HEAD = b"\x1a\x45\xdf\xa3\x01\x00\x00\x00\x00\x00\x00\x23"


@pytest.mark.parametrize(
    ("head", "expected_extension"),
    [
        (WAV_HEAD, "wav"),
        (MP3_HEAD_ID3, "mp3"),
        (MP3_HEAD_SYNC, "mp3"),
        (M4A_HEAD, "m4a"),
        (OGG_HEAD, "ogg"),
        (WEBM_HEAD, "webm"),
    ],
)
def test_detect_audio_format_recognizes_supported_signatures(
    head: bytes, expected_extension: str
) -> None:
    fmt = detect_audio_format(head)
    assert fmt.extension == expected_extension


def test_detect_audio_format_rejects_html_error_page() -> None:
    fake = b"<!DOCTYPE html><html><body>Error</body></html>"
    with pytest.raises(UnsupportedAudioFormatError):
        detect_audio_format(fake)


def test_detect_audio_format_rejects_empty_bytes() -> None:
    with pytest.raises(UnsupportedAudioFormatError):
        detect_audio_format(b"")


def test_detect_audio_format_rejects_random_bytes() -> None:
    with pytest.raises(UnsupportedAudioFormatError):
        detect_audio_format(b"\x00\x01\x02\x03\x04\x05\x06\x07")
