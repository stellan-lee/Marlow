"""No model, microphone, network, or platform tools are needed for these tests."""

from pathlib import Path
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from plugins.voice import macos, whisper


_HEADER = b"OggS" + bytes(24) + b"OpusHead\x01\x01" + bytes(12)


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"file:///private/path",
        b"OggS" + bytes(100),
        _HEADER + bytes(12 * 1024 * 1024),
    ],
)
def test_invalid_input_never_runs_ffmpeg(monkeypatch, data):
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail())
    with pytest.raises(ValueError):
        whisper.transcribe(data)


def test_decode_uses_audio_pipe_and_enforces_samples(monkeypatch):
    np = pytest.importorskip("numpy")
    monkeypatch.setattr(whisper, "_MAX_SECONDS", 1)
    monkeypatch.setattr(whisper, "_model", lambda: pytest.fail())
    for length in (16_000, 16_001):
        run = Mock(
            return_value=SimpleNamespace(stdout=np.zeros(length, dtype="<f4").tobytes())
        )
        monkeypatch.setattr(subprocess, "run", run)
        if length == 16_000:
            assert whisper.transcribe(_HEADER) == ""
        else:
            with pytest.raises(ValueError):
                whisper.transcribe(_HEADER)
        args = run.call_args.args[0]
        assert args[args.index("-i") + 1] == "pipe:0"
        assert args[args.index("-protocol_whitelist") + 1] == "pipe"
        assert run.call_args.kwargs["input"] == _HEADER
        assert run.call_args.kwargs["timeout"] <= 20


def test_transcription_uses_vad_and_simplifies_only_chinese(monkeypatch):
    np = pytest.importorskip("numpy")
    monkeypatch.setattr(whisper, "_decode", lambda _: np.ones(16_000))
    model = Mock()
    monkeypatch.setattr(whisper, "_model", lambda: model)
    monkeypatch.setattr(whisper, "_simplify", lambda text: text.replace("核對", "核对"))
    for lang, text, expected in (
        ("zh", " 核對 ", "核对"),
        ("en", " Hello! ", "Hello!"),
    ):
        model.transcribe.return_value = (
            [SimpleNamespace(text=text)],
            SimpleNamespace(language=lang),
        )
        assert whisper.transcribe(_HEADER) == expected
        assert model.transcribe.call_args.kwargs["vad_filter"]
        assert not model.transcribe.call_args.kwargs["condition_on_previous_text"]


def test_whisper_uses_only_local_files(monkeypatch, tmp_path):
    fw = pytest.importorskip("faster_whisper")
    whisper._model.cache_clear()
    model = Mock()
    locate = Mock(return_value=str(tmp_path))
    monkeypatch.setattr(fw, "download_model", locate)
    monkeypatch.setattr(fw, "WhisperModel", model)
    with pytest.raises(RuntimeError):
        whisper._model()
    model.assert_not_called()
    locate.assert_called_once_with("base", local_files_only=True, use_auth_token=False)


@pytest.mark.parametrize(
    "text, voice",
    [
        ("--output=/tmp/file [[slnc 99999]] Check this.", "Samantha"),
        ("你好，世界。", "Tingting"),
    ],
)
def test_private_safe_synthesis(monkeypatch, text, voice):
    run = Mock(side_effect=[SimpleNamespace(), SimpleNamespace(stdout=_HEADER)])
    monkeypatch.setattr(subprocess, "run", run)
    assert macos.synthesize(text) == _HEADER
    say, encode = run.call_args_list
    cmd = say.args[0]
    assert cmd[:3] == [macos._SAY, "-v", voice]
    assert text not in cmd and cmd[-2:] == ["-f", "-"]
    assert b"[[" not in say.kwargs["input"]
    assert not Path(cmd[cmd.index("-o") + 1]).parent.exists()
    assert "libopus" in encode.args[0]
    assert encode.args[0][-2:] == ["ogg", "pipe:1"]


def test_rejects_empty_and_bounds_long_synthesis():
    with pytest.raises(ValueError):
        macos.synthesize("\x00\n ")
    assert macos._speech("蓝" * 5000)[1].endswith("更多内容请看文字。")
    assert len(macos._speech("a" * 5000)[1]) <= 800


def test_cleanup_on_timeout(monkeypatch):
    run = Mock(side_effect=subprocess.TimeoutExpired("say", 25))
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(subprocess.TimeoutExpired):
        macos.synthesize("Hello")
    path = Path(run.call_args.args[0][4])
    assert not path.parent.exists()
