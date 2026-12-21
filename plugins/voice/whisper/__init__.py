"""Offline, bounded Ogg Opus voice-note transcription. No model downloads."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
import subprocess
from threading import Lock


_FFMPEG = "/opt/homebrew/bin/ffmpeg"
_UCONV = "/opt/homebrew/opt/icu4c/bin/uconv"
_RATE = 16_000
_MAX_SECONDS = 300
_LOCK = Lock()


@lru_cache(maxsize=1)
def _model():
    from faster_whisper import WhisperModel, download_model

    path = Path(download_model("base", local_files_only=True, use_auth_token=False))
    # Without the tokenizer, faster-whisper can fall back to a network fetch.
    if not all(
        (path / name).is_file()
        for name in ("model.bin", "tokenizer.json", "config.json")
    ):
        raise RuntimeError("Local Whisper base files are incomplete")
    return WhisperModel(
        str(path),
        device="cpu",
        compute_type="int8",
        local_files_only=True,
        cpu_threads=4,
    )


def probe() -> None:
    """Verify local prerequisites without opening a microphone or a network connection."""
    from faster_whisper.vad import get_vad_model

    subprocess.run(
        [_FFMPEG, "-version"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=5,
    )
    with _LOCK:
        _model()
        get_vad_model()


def _decode(audio: bytes):
    import numpy as np

    # Never ask FFmpeg to autodetect arbitrary playlists, files, or URLs.
    # Count decoded samples with a fresh clock instead of trusting timestamps.
    try:
        data = subprocess.run(
            [
                _FFMPEG,
                "-nostdin",
                "-v",
                "error",
                "-xerror",
                "-max_alloc",
                "33554432",
                "-protocol_whitelist",
                "pipe",
                "-threads",
                "1",
                "-f",
                "ogg",
                "-i",
                "pipe:0",
                "-map",
                "0:a:0",
                "-af",
                f"aresample={_RATE},asetpts=N/SR/TB",
                "-ac",
                "1",
                "-t",
                str(_MAX_SECONDS + 1),
                "-fs",
                str((_MAX_SECONDS + 2) * _RATE * 4),
                "-f",
                "f32le",
                "pipe:1",
            ],
            input=audio,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=20,
            check=True,
        ).stdout
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as exc:
        raise ValueError("Invalid voice audio") from exc
    samples = np.frombuffer(data, dtype="<f4")
    if not 0 < samples.size <= _MAX_SECONDS * _RATE or not np.isfinite(samples).all():
        raise ValueError("Invalid voice duration or samples")
    return samples


def _simplify(text):
    # Base Whisper often chooses traditional Chinese for Mandarin. Use the
    # local ICU transform when available, preserving the transcript otherwise.
    if text and Path(_UCONV).is_file():
        try:
            return (
                subprocess.run(
                    [
                        _UCONV,
                        "-f",
                        "utf-8",
                        "-t",
                        "utf-8",
                        "-x",
                        "Traditional-Simplified",
                    ],
                    input=text,
                    encoding="utf-8",
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    timeout=4,
                    check=True,
                ).stdout
                or text
            )
        except (OSError, subprocess.SubprocessError, UnicodeError):
            pass
    return text


def transcribe(audio: bytes) -> str:
    if (
        not isinstance(audio, bytes)
        or not 47 <= len(audio) <= 12 * 1024 * 1024
        or not audio.startswith(b"OggS")
        or audio[28:36] != b"OpusHead"
        or audio[37] not in (1, 2)
    ):
        raise ValueError("Expected a bounded Ogg Opus voice note")
    with _LOCK:
        samples = _decode(audio)
        if (
            samples.size < _RATE // 5
            or max(abs(samples.min()), abs(samples.max())) < 0.002
        ):
            return ""
        segments, info = _model().transcribe(
            samples,
            task="transcribe",
            vad_filter=True,
            vad_parameters={"min_silence_duration_ms": 500},
            condition_on_previous_text=False,
            beam_size=3,
            temperature=0.0,
        )
        text = "".join(piece.text for piece in segments).strip()
        return _simplify(text) if info.language == "zh" else text
