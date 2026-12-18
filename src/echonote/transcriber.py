"""転写モジュール — Haas-ja（sherpa-onnx）/ mlx-whisper ラッパー。プラットフォーム統一出力を返す。"""

from __future__ import annotations

import gc
import os
import shutil
import subprocess
import sys
import tempfile
import wave
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path

import psutil

Segment = dict  # {"start": float, "end": float, "text": str}

WHISPER_MODELS = ["tiny", "base", "small", "medium", "large-v2", "large-v3", "large-v3-turbo"]

_SAMPLE_RATE = 16_000
_CHUNK_SECONDS = 30
_mlx_model_cache: dict = {}

# Haas-ja
_HAAS_MODEL_REPO = "csukuangfj/sherpa-onnx-nemo-haas-ja-v1.0-int8"
_HAAS_MODEL_FILES = (
    "encoder.int8.onnx",
    "decoder.int8.onnx",
    "joiner.int8.onnx",
    "tokens.txt",
)
_HAAS_MODEL_DIR = Path.home() / ".cache" / "echonote" / "haas-ja-int8"
_SILERO_VAD_REPO = "R4kSo1997/sherpa-onnx-silero-vad-v5"
_SILERO_VAD_PATH = Path.home() / ".cache" / "echonote" / "silero_vad.onnx"
_haas_cache: dict = {}  # recognizer のシングルトンキャッシュ

# Windows: システム環境の古い ORT DLL が sherpa-onnx に混入するのを防ぐため
# venv の onnxruntime capi を PE ローダーの検索パスに明示的に追加する。
if sys.platform == "win32":
    try:
        import onnxruntime as _ort

        os.add_dll_directory(str(Path(_ort.__file__).parent / "capi"))
        del _ort
    except Exception:
        pass


def _get_cpu_threads() -> int:
    """CPU スレッド数を返す。ECHONOTE_CPU_THREADS 環境変数でオーバーライド可能。

    デフォルト: 物理コア数 // 2（HT/SMT を除いた実コアの半分）。
    """
    env = os.environ.get("ECHONOTE_CPU_THREADS", "")
    if env.isdigit() and int(env) > 0:
        return int(env)
    physical = psutil.cpu_count(logical=False) or 2
    return max(1, physical // 2)


def haas_models_cached() -> bool:
    """Haas モデルと Silero VAD モデルがローカルにキャッシュ済みか返す。"""
    return (
        all((_HAAS_MODEL_DIR / f).exists() for f in _HAAS_MODEL_FILES)
        and _SILERO_VAD_PATH.exists()
    )


def _ensure_haas_assets() -> tuple[Path, Path]:
    """Haas モデルと Silero VAD モデルを返す。未DLなら自動ダウンロード。"""
    from huggingface_hub import hf_hub_download, snapshot_download

    _HAAS_MODEL_DIR.mkdir(parents=True, exist_ok=True)
    _SILERO_VAD_PATH.parent.mkdir(parents=True, exist_ok=True)

    if not all((_HAAS_MODEL_DIR / f).exists() for f in _HAAS_MODEL_FILES):
        print("[transcriber] Haas モデルをダウンロード中（初回のみ）...", flush=True)
        snapshot_download(
            repo_id=_HAAS_MODEL_REPO,
            local_dir=str(_HAAS_MODEL_DIR),
            allow_patterns=list(_HAAS_MODEL_FILES),
        )

    if not _SILERO_VAD_PATH.exists():
        print("[transcriber] Silero VAD モデルをダウンロード中（初回のみ）...", flush=True)
        hf_hub_download(
            repo_id=_SILERO_VAD_REPO,
            filename="silero_vad.onnx",
            local_dir=str(_SILERO_VAD_PATH.parent),
        )

    return _HAAS_MODEL_DIR, _SILERO_VAD_PATH


def _get_haas_recognizer():
    """Haas recognizer をシングルトンとして返す。"""
    import sherpa_onnx

    if "recognizer" not in _haas_cache:
        model_dir, _ = _ensure_haas_assets()
        _haas_cache["recognizer"] = sherpa_onnx.OfflineRecognizer.from_transducer(
            encoder=str(model_dir / "encoder.int8.onnx"),
            decoder=str(model_dir / "decoder.int8.onnx"),
            joiner=str(model_dir / "joiner.int8.onnx"),
            tokens=str(model_dir / "tokens.txt"),
            model_type="nemo_transducer",
            num_threads=_get_cpu_threads(),
            provider="cpu",
        )
    return _haas_cache["recognizer"]


def _stream_haas(
    audio_path: str,
    on_chunk: Callable[[int, int, float, float], None] | None = None,
):
    """Haas + Silero VAD で音声を転写し、セグメントを順次 yield する。"""
    import numpy as np
    import sherpa_onnx

    _SR = 16_000
    _VAD_WINDOW = 512  # Silero VAD の処理単位
    # 話者分離の粒度を保つため20秒でハードクリップする
    _MAX_SAMPLES = int(20 * _SR)

    _, silero_path = _ensure_haas_assets()
    recognizer = _get_haas_recognizer()

    # 16kHz WAV に変換
    tmp_wav = tempfile.mktemp(suffix=".wav")
    try:
        subprocess.run(
            ["ffmpeg", "-y", "-i", audio_path, "-ar", str(_SR), "-ac", "1", "-c:a", "pcm_s16le", tmp_wav],
            capture_output=True,
            check=True,
        )
        with wave.open(tmp_wav) as wf:
            frames = wf.readframes(wf.getnframes())
            audio = np.frombuffer(frames, dtype=np.int16).astype(np.float32) / 32768.0
    finally:
        with suppress(OSError):
            os.unlink(tmp_wav)

    # Silero VAD で音声区間を検出
    vad_config = sherpa_onnx.VadModelConfig(
        silero_vad=sherpa_onnx.SileroVadModelConfig(
            model=str(silero_path),
            threshold=0.12,
            min_silence_duration=1.2,
            min_speech_duration=0.3,
            max_speech_duration=15.0,
        ),
        sample_rate=_SR,
    )
    vad = sherpa_onnx.VoiceActivityDetector(vad_config, buffer_size_in_seconds=60)

    speech_segments: list[tuple[int, np.ndarray]] = []

    def _drain_vad() -> None:
        while not vad.empty():
            seg = vad.front
            speech_segments.append((seg.start, np.array(seg.samples, dtype=np.float32)))
            vad.pop()

    for i in range(0, len(audio), _VAD_WINDOW):
        chunk = audio[i : i + _VAD_WINDOW]
        if len(chunk) < _VAD_WINDOW:
            chunk = np.pad(chunk, (0, _VAD_WINDOW - len(chunk)))
        vad.accept_waveform(chunk)
        _drain_vad()  # バッファ溢れを防ぐため投入ごとにポップ

    vad.flush()  # 末尾セグメントを確定（忘れると消失する）
    _drain_vad()

    # VADが max_speech_duration を超えるセグメントを返す場合があるため
    # アプリ側で _MAX_SAMPLES でハードクリップして分割する
    clipped: list[tuple[int, np.ndarray]] = []
    for start_sample, samples in speech_segments:
        offset = 0
        while offset < len(samples):
            clipped.append((start_sample + offset, samples[offset : offset + _MAX_SAMPLES]))
            offset += _MAX_SAMPLES

    total = len(clipped)
    for idx, (start_sample, samples) in enumerate(clipped):
        start_sec = start_sample / _SR
        end_sec = start_sec + len(samples) / _SR

        if on_chunk:
            on_chunk(idx, total, start_sec / 60, end_sec / 60)

        stream = recognizer.create_stream()
        stream.accept_waveform(_SR, samples)
        recognizer.decode_stream(stream)
        text = stream.result.text.strip()

        if text:
            yield {"start": start_sec, "end": end_sec, "text": text}


def _check_ffmpeg() -> None:
    if shutil.which("ffmpeg") is None:
        raise RuntimeError(
            "ffmpeg が見つかりません。インストールしてください。\n"
            "  Windows: https://ffmpeg.org/download.html\n"
            "  Mac: brew install ffmpeg"
        )


def _patch_mlx_model_cache() -> None:
    """mlx-whisper の load_model にモジュールレベルキャッシュを注入する。"""
    try:
        import mlx_whisper.load_models as _lm
    except ImportError:
        return
    if getattr(_lm, "_echonote_patched", False):
        return
    _orig = _lm.load_model

    def _cached(path_or_hf_repo: str):
        if path_or_hf_repo not in _mlx_model_cache:
            _mlx_model_cache[path_or_hf_repo] = _orig(path_or_hf_repo)
        return _mlx_model_cache[path_or_hf_repo]

    _lm.load_model = _cached
    _lm._echonote_patched = True


def _stream_mlx_whisper(
    audio_path: str,
    model_size: str,
    language: str,
):
    import mlx_whisper

    _patch_mlx_model_cache()

    _MODEL_MAP = {
        "large-v3-turbo": "mlx-community/whisper-large-v3-turbo",
        "large-v3": "mlx-community/whisper-large-v3",
        "medium": "mlx-community/whisper-medium",
        "small": "mlx-community/whisper-small",
        "base": "mlx-community/whisper-base",
        "tiny": "mlx-community/whisper-tiny",
    }
    repo = _MODEL_MAP.get(model_size, f"mlx-community/whisper-{model_size}")
    lang = language if language != "auto" else None
    chunk_samples = _SAMPLE_RATE * _CHUNK_SECONDS

    audio = mlx_whisper.audio.load_audio(audio_path)
    try:
        offset = 0
        while offset < len(audio):
            chunk = audio[offset : offset + chunk_samples]
            offset_sec = offset / _SAMPLE_RATE
            result = mlx_whisper.transcribe(chunk, path_or_hf_repo=repo, language=lang)
            for s in result.get("segments", []):
                text = s["text"].strip()
                if text:
                    yield {"start": s["start"] + offset_sec, "end": s["end"] + offset_sec, "text": text}
            try:
                import mlx.core as mx

                mx.clear_cache()
            except AttributeError:
                pass
            offset += chunk_samples
    finally:
        _mlx_model_cache.clear()
        gc.collect()


def transcribe_stream(
    audio_path: str | Path,
    engine: str = "haas",
    model_size: str = "large-v3-turbo",
    language: str = "ja",
    on_chunk: Callable[[int, int, float, float], None] | None = None,
):
    """音声ファイルを転写し、セグメントを順次 yield する。

    engine: "haas"（デフォルト・日本語専用）または "whisper"（Mac のみ mlx-whisper）。
    on_chunk(idx, total, start_min, end_min): 区間処理開始時に呼ばれるコールバック。
    """
    _check_ffmpeg()
    audio_path = str(audio_path)

    if engine == "haas":
        yield from _stream_haas(audio_path, on_chunk=on_chunk)
        return

    if engine == "whisper":
        if sys.platform != "darwin":
            raise RuntimeError("Whisper エンジンは Mac（mlx-whisper）でのみ利用できます。")
        try:
            yield from _stream_mlx_whisper(audio_path, model_size, language)
        except ImportError as e:
            raise RuntimeError(
                "mlx-whisper がインストールされていません。`uv sync --extra mac` を実行してください。"
            ) from e
        return

    raise ValueError(f"未対応のエンジンです: {engine}")


def transcribe(
    audio_path: str | Path,
    engine: str = "haas",
    model_size: str = "large-v3-turbo",
    language: str = "ja",
) -> list[Segment]:
    """音声ファイルを転写して [{start, end, text}] を返す。"""
    return list(
        transcribe_stream(
            audio_path,
            engine=engine,
            model_size=model_size,
            language=language,
        )
    )
