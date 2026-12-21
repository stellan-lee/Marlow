"""Local macOS speech synthesis to mono Ogg Opus voice notes."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

_SAY = "/usr/bin/say"
_FFMPEG = "/opt/homebrew/bin/ffmpeg"
_MAX_TEXT = 800


def probe() -> None:
    """Render a short sample in each supported voice without audio playback."""
    for text in ("你好", "Hello"):
        synthesize(text)


def _speech(text):
    if not isinstance(text, str):
        raise ValueError("Expected plain text")
    # say understands embedded [[...]] speech commands. Disable that grammar
    # as well as control codes even for text assembled from tool results.
    plain = " ".join(re.sub(r"[\[\]\x00-\x1f\x7f]", " ", text).split())
    if not plain:
        raise ValueError("No text to speak")
    chinese = re.search(r"[\u3400-\u9fff]", plain[:_MAX_TEXT])
    if len(plain) > _MAX_TEXT:
        suffix = "。更多内容请看文字。" if chinese else ". See the text for the rest."
        plain = plain[: _MAX_TEXT - len(suffix)] + suffix
    return ("Tingting" if chinese else "Samantha"), plain


def synthesize(text: str) -> bytes:
    voice, message = _speech(text)
    with TemporaryDirectory(prefix="marlow-say-") as directory:
        path = Path(directory) / "speech.aiff"
        # Pass text only on stdin. Even a leading '-' cannot select options.
        subprocess.run(
            [_SAY, "-v", voice, "-o", str(path), "-f", "-"],
            input=message.encode("utf-8"),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=25,
            check=True,
        )
        result = subprocess.run(
            [
                _FFMPEG,
                "-nostdin",
                "-v",
                "error",
                "-f",
                "aiff",
                "-i",
                str(path),
                "-map_metadata",
                "-1",
                "-t",
                "295",
                "-ac",
                "1",
                "-ar",
                "48000",
                "-c:a",
                "libopus",
                "-application",
                "voip",
                "-b:a",
                "32k",
                "-f",
                "ogg",
                "pipe:1",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=15,
            check=True,
        ).stdout
    if not result.startswith(b"OggS") or result[28:36] != b"OpusHead":
        raise RuntimeError("Voice encoding failed")
    return result
